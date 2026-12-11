# Xean 原生配置案例

下文为方案内的逻辑路径。对已初始化的课题，从网页直接编辑；在磁盘上将改过的文件保存到课题的 `config/` 下，相同路径的共享文件由框架自动读取。

本例把 [Xean](https://github.com/chaoxu/xean) 的科研方法表达为框架自己的角色、状态材料、权限和任务触发：探索数学笔记，协调验证，依次检查来源、正确性、任务要求，再提取精确命题、独立盲证并比较重构结果。科研数据全部使用原生 `graph`、`list` 和 `message_board`，执行实例直接调用 `state.*`。

本配置没有专用 Python 调度器、笔记账本、`read_notes`、`submit_*` 工具或运行扩展。`deployment.extensions` 为空；`tools/` 中只有说明。`scripts/` 只保存开发期的原文核验脚本，不参与研究执行。

## 配置约定

`states/`、`characters/` 和 `flows/` 的文件名就是标识，不在文件中重复声明 `id`；同名显示名称、共享作用域、默认新会话和无限循环均由系统补齐。真正影响科研过程的字段解释、权限、模型准入、触发条件与工具选择仍显式保留。

本节点的公共型号只在 `agents.yaml` 的 `deployment.defaults.model` 填写一次；某组需要不同型号时再在该组覆盖。配置只有一个执行端时系统自动选用。`init --model` 会更新本机默认型号及模板中需要匹配的模型准入名单；名单是执行资格要求，仍与本机型号选择分别配置。

实例私有材料仅由材料的 `scope: instance_private` 和角色读写权限表达；角色不再重复列出 `private_states`。本例显式写出的 `native_*` 提示词路径、只读/写入范围、任务绑定和必读资产都有实际作用，不应为了减少行数而删除。

## 原始材料与运行提示词

固定来源为 Xean 4.5.0，提交 `26669ebb071f8fc13e8a51f66a474d7ce9af387a`，MIT 许可。`assets/upstream/` 保存原始说明、研究规则、源码摘取和许可证；`assets/provenance.json` 记录路径、字节数和 SHA-256。

原来的七份 system 提示词仍逐字保存在 `prompts/explorer.md`、`coordinator.md`、`coordinator_verify_on_solution.md`、`verifier.md`、`statement.md`、`proof.md`、`reconstruction.md`。它们含有上游工具和数据约定，因此作为保真来源保留。

实际角色使用独立命名的 `prompts/native_*.md`：保留科研判断、证据依赖、独立证明和不确定性处理的原始要求，把读写操作适配为原生状态接口。这样不会让模型收到已经不存在的提交工具指令。角色还读取 `project.yaml` 中的研究问题，以及 `assets/native/state-protocol.md` 中的材料说明。

**科研判定由角色提示词完成。** 本例保留同一尝试四类检查、有效支持闭包和纠正后重新盲证的科研规则，但没有移植上游的确定性接受器。框架硬保证作者身份、记录权限、有效状态引用、结案必需理由和证据，以及执行生命周期；数学判定和验证顺序由配置中的角色依据这些材料执行。不能把本例描述为上游程序逐函数或逐 token 等价复现。

## 八个角色与科研链

| 角色 | 原生执行方式 | 科研工作 |
| --- | --- | --- |
| `explorer` | 按 exploration_tasks 触发，每个科学轮次新会话 | 读取笔记索引、核验结果和反馈，写入新的数学笔记，提出事实采纳提案 |
| `coordinator` | 持续单轮循环，每轮新会话，项目内最多一个 | 补充忠实摘要，按提案发布检查任务，依据独立报告采纳或驳回，记录项目完成 |
| `source` | `review_tasks.kind=source` 触发 | 检查来源、外部结果的条件和声明的依赖 |
| `correctness` | `review_tasks.kind=correctness` 触发 | 检查原论证、边界情形、反例和支撑结论 |
| `requirements` | `review_tasks.kind=requirements` 触发 | 判断是否满足原问题的全部完成条件 |
| `statement` | `review_tasks.kind=statement` 触发 | 提取精确目标和准许前提，建立独立的盲证输入 |
| `proof` | `proof_tasks` 触发，全新会话 | 只根据绑定任务中的命题和前提独立证明 |
| `reconstruction` | `review_tasks.kind=reconstruction` 触发 | 比较原论证与独立证明；判断命题提取是否忠实，必要时要求重新提取和证明 |

前三类检查按来源、正确性、任务要求的顺序进行；遇到 `FAIL` 或 `INCONCLUSIVE` 就结束该候选的本次尝试。用于后续研究的辅助结果可以只申请来源和正确性检查；申请完成原任务的候选必须通过四类检查，其中第四类重构检查包含命题提取、盲证和比较三个角色。

支持关系是科研依据：未建立的生成性前提必须先检查，未独立重构的生成性祖先也要进入盲证目标。重构比较为每个目标分别写报告；一个候选的 `PASS` 不能代替所有前提的检查。已独立重构的结论只能在原有条件下作为准许前提复用。外部来源记录需明确陈述、假设和出处，并经过配置中指定的来源与正确性检查。

本例使用任务链连接不同权限的角色。框架的单实例 `flow` 不切换角色身份，因此这里无需 flow YAML；`flows/README.md` 说明这一选择。

## 十一种原生材料

| 材料 | 结构 | 含义 |
| --- | --- | --- |
| `notes` | graph | 完整数学笔记和依赖边；正文不可变，状态为 `unreviewed`、`verified` 或 `dead` |
| `facts` | graph | 正式采纳的数学结果，保留原笔记和支持引用 |
| `proposals` | 普通 list | 申请把精确候选写入事实图；提案 ID 同时标识验证尝试 |
| `review_tasks` | list | 协调者为各检查阶段发布的工作，原生任务触发据此建立实例 |
| `checks` | list | 只追加的检查报告、命题提取结果和命题纠正请求 |
| `proof_tasks` | list | 命题提取者构建的盲证输入；目标与可假设前提严格区分 |
| `proofs` | list | 独立证明结果，仍需重构比较，不能自动视为正确 |
| `filings` | list | 缺失摘要的索引补充，不改写原笔记，也不授予正确性 |
| `review_feedback` | message_board | 关联到具体提案的驳回或需修改意见 |
| `campaign` | list | 协调者正式声明的项目完成记录 |
| `user_messages` | list | 框架保存的用户消息，供获得权限的角色读取 |

笔记的 `support_refs` 使用核心 `{material,id}` 引用，是完整依赖来源；关系边不会自动生成，需要图遍历时再增加原生依赖边，方向为“依赖者 → 前提”。查询失效前提的下游时，用 `where: {"domain.support_refs": {"contains": {"material": "notes", "id": "实际前提ID"}}}` 查数组并递归读取，不能仅遍历可能缺失的边。`state.query` 可以分页、选择字段并遍历关系。修正数学内容应新建笔记和提案；撤销旧结论用状态或作废操作，避免覆盖其历史依据。

`checks` 中自称的 `kind` 不是身份凭证。协调者要同时检查系统生成的 `author.role_id`、任务引用、提案引用和目标笔记；同一提案的四类 `PASS` 才能组成该尝试的完成依据，不能拼接多个失败尝试。依赖失效时，协调者根据图中关系处理受影响的笔记和事实。

## 阅读与写入的边界

研究者可写新笔记、可向 proposals 列表新增候选，但不能直接写事实、确认笔记正确、改变提案结果或宣布项目完成。各检查者只写检查报告和处理自己绑定的任务；协调者独占事实图的正式写入、提案结论和项目完成材料。

正式采纳使用普通写接口：先复制候选 domain.candidate 的科学正文，向事实 domain 加入 proposal_ref 后执行 state.append；实际提交后，再将候选设为 accepted，填写 reason 和包含事实、审查报告的 evidence_refs。核心检查字段、权限、状态和引用有效性，不强制候选—成果匹配或跨记录唯一性。协调者应检查可信作者、完整审查链并先查询已有成果，不能审查自己的候选。

驳回或待修订时，协调者向 review_feedback 追加 message，entry.thread_ref 和 domain.proposal_ref 均引用本次提案；结案的 evidence_refs 指向具体意见帖。同一提案的补充说明继续回帖，重提使用新提案的独立主题。研究者下一轮读取报告并形成新候选。撤销事实时，研究者写普通 invalidate 候选，target_ref 指向真实事实，协调者核验独立失败依据后执行 state.invalidate，并以 reason/evidence_refs 关联候选、报告和实际目标。INCONCLUSIVE 不代表证明错误，requirements 失败不使一个正确的局部结果失效。

## 盲证明的信息隔离

`proof` 角色只可读取**正在执行的绑定 `proof_tasks` 记录**，并且仅见 `targets`、`premises` 和必要的记录标识、状态。原始候选、检查报告、协调意见、其他盲证任务和笔记图都没有读取授权。候选和提取任务的来源引用虽保存在材料中，仍由字段权限隐藏；不存在自动注入的原证明缓存。

`records: bound_record` 依据底层已经准入的执行身份判定，不能由模型在工具参数中声明。角色只能完成自己的任务，不能通过知道另一个记录 ID 来读写它。

盲证输出只包含自己的 `proof_task_ref` 和 `joint_proof`。为了避免在恢复时重复发表同一结果，角色可查询自己写过的证明记录的任务引用；旧证明的正文仍不开放给它。新会话只从原问题和本次盲证材料推导。

命题提取者仍必须忠实地筛选文字，避免把证明方法塞进目标或前提。这是角色的科研职责；字段隔离不会自动判断一句文本是不是泄露了证明技巧。重构比较者发现提取不忠实或夹带方法时，写入 `CORRECT_STATEMENT` 和完整修正批次；协调者为同一提案新建命题提取任务、命题包、独立证明及比较任务，并匹配最新纠正报告及新任务引用。去重针对仍在 pending 的任务，已经 done 的同类任务不阻塞这次重做；旧 READY 或旧证明不能充当新一轮的结果。纠正报告不能直接算成数学通过。

## Worker 结束与继续

框架只在确认上一 worker 已退出后开启下一轮。失败 worker 没有提交科研结果时，任务仍是 `pending`，新轮次继续处理同一个绑定任务；不需要另写人工恢复计数或研究账本。未经确认的退出不会启动替代 worker。

检查报告提交成功后，实例明确把绑定任务设为 `done`。已有结果、任务状态和调用回执都在原生状态中可查询。未知写入结果必须等待原操作确定，不能重新制造一个提交。worker 自己怎样组织推理或恢复内部工具操作由执行端处理。

## 创建和运行

从框架目录安装并创建自己的配置副本：

```bash
python scripts/bootstrap.py
.venv/bin/python -m cordate init workspace/xean --template xean --model YOUR_MODEL_ID
.venv/bin/python -m cordate validate workspace/xean
.venv/bin/python -m cordate doctor workspace/xean
```

将 `YOUR_MODEL_ID` 换成所选执行端实际支持的模型，配置其认证。本例默认 Pi 执行端；也可按框架执行端文档替换执行端或通过插件宿主执行。示例中的模型名只作配置示意。

第一次启动前编辑 `workspace/xean/config/project.yaml`，写清问题、前提、符号定义和完成标准。默认问题取自上游示例：对实数 `x >= 1` 证明 `x² >= x`。这个文件会交给所有角色，包括盲证者，所以不要把候选证明或验证报告填入其中。正式运行中的原任务应保持稳定；新方向和意见通过共享状态或用户消息补充。

```bash
.venv/bin/python -m cordate run workspace/xean --no-auto-drive
.venv/bin/python -m cordate run workspace/xean
```

这两行分别是查看工作台和启用自动执行的启动方式，按需要选择。`agents.yaml` 可以设置执行端、实例组、模型和限额。案例所有角色默认在主节点运行，每种检查角色并发上限为 1，探索与协调按各自轮次循环；任务的先后关系来自已发布状态和协调角色的规则。

## 与上游程序的明确差异

| 项目 | 本例的处理 |
| --- | --- |
| 科研角色、四类检查、生成性依赖、独立证明 | 在原生材料与运行提示词中保留研究规则 |
| 上游原始提示词与源码 | 固定版本逐字归档；运行提示词另存并显式适配工具和字段 |
| 原笔记、检查账本、六个专用提交/读取工具 | 使用内置 graph/list/message_board 与 `state.*` |
| 确定性验证顺序和接受判定 | 由协调角色的提示词执行；不再以专用策略脚本重算业务状态 |
| UTF-16 验证窗口、单次恢复的纠正调用上限 | 使用分页任务和框架失败恢复；不复制上游调用缓存/窗口调度器 |
| maxExplorerTurns / verifyOnSolution | assets/research.json 默认 10 轮与 false，冻结到 search_runs；只计实际产出笔记的科学轮次，先处理最后一轮核验再结束 |
| 上游探索—协调—核验交替 | coordinator 发 exploration_tasks，产出笔记后选择并处理全部核验，再发下一轮；不再常驻并行探索 |
| 可选来源搜索和 Pi 专用运行环境 | 沿用无搜索来源检查方法，执行环境交给选定执行端 |

这些差异是把科研方法表达成框架配置后的行为边界。本例没有声称相同 token 调用序列、同样的求解成绩或已经完成真实模型科研实验。

## 验证

核对配置无业务扩展、原文及原提示词哈希：

```bash
.venv/bin/python examples/xean/scripts/verify_profile.py
```

需要 Node.js 支持 TypeScript 类型擦除时，可直接从归档上游纯函数复核七份原始 system 文本：

```bash
node examples/xean/scripts/check_prompt_fidelity.mjs
```

真实核心集成测试使用受控执行结果，不调用付费模型：

```bash
.venv/bin/python -m unittest discover -s tests -p test_xean_profile_invariants.py -v
```

测试覆盖完整八角色链、原生提案与事实来源、报告身份、反馈、图依赖、盲证的记录/字段隔离，以及 worker 失败后确认退出再继续。科学检查结果由测试执行端提供；这些测试验证接口与边界，没有用硬编码测试替代实际科研判定。

## 普通候选与执行准入

候选是普通 proposals 列表，用 domain.target_material/action/target_ref/candidate 表达请求；本配置使用 read/write 权限；框架另支持原生 propose，本例保留普通列表以关联多阶段检查尝试。新事实的 domain.proposal_ref 指向候选；结案通过 reason/evidence_refs 记录真实成果和报告。状态层强制字段、权限、引用和状态约束，科学对应、防自审和跨记录避免重复由协调角色检查，没有隐藏审批器或兼容接口。协调者与审核角色绑定共同 reviewer_models 名单，执行前通过可信后端/宿主预检与共同准入才会开始。默认 YOUR_MODEL_ID 在项目初始化时替换，不在执行结束后根据结果决定是否有资格。

## 触发配置与单项输入

`agents.yaml` 的 `triggers` 按 review_tasks 的 kind 和独立的 proof_tasks 派发六类科研角色，每项任务只产生一个对应角色的全网处理名额。任务链仍由 coordinator 与 statement 角色写入普通材料，不把这些依赖合并成无顺序的并行触发。

实例启动时只注入其绑定来源记录的可读字段；隐藏的来源指针和其它任务不会进入初始输入。记录范围使用 `bound_record`，字段选择直接复用角色的 read 权限，无须另写触发输入模板。其它材料仍按角色权限读取。角色文件不再包含 activation 或重复的触发规则。

触发在记录进入匹配条件时登记；重复扫描、重启和同步不会重新派发同一次事件，离开后重新进入可产生新事件。现有角色通过 `task_completion.status_in` 判断自己的任务结束，已确认退出但任务仍未完成时继续下一轮。触发条件不再兼任实例结束条件。上述名额属于全网；本节点 `max_concurrent` 只控制承接容量，执行前仍须通过模型和共同授权检查。

## 检查产物的结案约束

review_tasks 和 proof_tasks 结束为 done 前必须提供有效 evidence_refs。检查结果先写 checks，盲证明先写 proofs；不要用目标任务自己或无关记录代替成果。proof 角色只需读取自己结果的引用元数据，仍不能读取其他证明正文。程序核对引用存在及权限，候选尝试、检查种类和数学支持性仍由各角色核验。


## 二次核对：科学轮次、提名与输入边界

新增的两份普通材料保留原方法：search_runs 固定原题、完整完成标准、max_explorer_turns（默认10）和 verify_on_solution（默认false）；exploration_tasks 是每轮探索的绑定任务。coordinator 保持常驻，但 explorer 只有收到该任务才工作。先处理外部输入笔记，再发探索；完成一轮后先补索引、选择并处理全部核验，才发下一轮。失败执行继续同一任务，不消耗新的科学轮次。verify_on_solution=true 时，只有完整解答候选出现才核验它及支持闭包。

协调者根据笔记摘要提名核验，即使 explorer 没有另写 proposals 也能建立尝试；包装候选的作者不等于数学笔记作者。独立 source/correctness/reconstruction FAIL 或死前提导致已采纳成果失效时，协调者依据这些独立证据立即作废，不再等待 explorer 新建撤回申请。

notes.detailed_summary 对应原 detailedSummary。可信提交系统可写 notes.external_verification={source,report}，explorer 字段权限禁止伪造；书目引用不等于外部核验。使用此凭据仍检查真实作者与支持有效性；被选为独立重构目标时仍须重构证明。

检查任务携带固定题面、note_text/note_summary 和完整 support_text；重构比较另有精确 statement_text/proof_text。核验角色对原笔记、事实、候选和其它证明只读元数据，不能读取整库证明来补当前论证。coordinator 负责忠实复制原文，原始引用保留以校验出处；盲证仍只见原题、目标陈述和准许前提。

有效解答仍写 campaign.accepted。无解但达到探索上限则在最后一轮核验处理完后，将 search_runs 设 finished，reason 明确 turn-limit 并附真实任务/报告；不制造 accepted 或假事实。项目结束依据 search_runs.finished，区分“找到解答”和“搜索耗尽”。这些选材、提名、轮次和充分性判断由普通协调角色执行；核心保证任务触发、真实权限、字段隔离、引用与完成证据，不假称恢复了上游确定性控制器。

这次 schema 改变应采用新方案；不要直接覆盖旧运行库。已复制的课题不会自动改写。新旧迁移保留所有笔记、尝试、核验与来源对应关系，再显式重建固定运行与未完成任务。


前提校验保留原 live-note 语义：新的 notes.support_refs 只接受 active 的 notes node，状态可为 unreviewed 或 verified，拒绝 dead；正式 facts 的 support_refs 则要求 verified。source/correctness 通过后立即把 note 标 verified，再处理 requirements/reconstruction；requirements FAIL 不会把正确数学降回未核验或判死。

本模板采用目标阶段调度。协调岗位须先切到对应阶段再派发任务，在最终验收阶段保存本模板原有的结项记录；成功提交时，工作台同时确认 complete 并记录验收引用。各岗位与允许的退回路径见本目录的 states/goal.yaml、角色权限及[内置模板阶段表](../../docs/reference-profiles.md#内置模板的阶段退回与最终验收)。
