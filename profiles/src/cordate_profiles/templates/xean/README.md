# Xean 原生配置案例

本例把 [Xean](https://github.com/chaoxu/xean) 的科研方法表达为框架自己的角色、状态材料、权限与 `tasks` 任务协作模型：探索数学笔记，协调验证，依次检查来源、正确性、任务要求，再通过 `blind_review` 的命题提取、独立盲证和重构比较完成第四类核验。全部科研数据使用原生 `graph`、`list` 和 `message_board`，执行实例直接调用 `state.*` 与 `task.*`。

本配置没有专用 Python 调度器、笔记账本、`read_notes`、`submit_*` 工具或运行扩展，也不使用 `goal` 阶段材料、材料触发器或 proposal 审批工作流。`deployment.extensions` 为空，`tools/` 中只有说明，`scripts/` 只保存开发期的原文核验脚本，不参与研究执行。

## 配置约定

`states/`、`characters/` 和 `flows/` 的文件名就是标识，不在文件中重复声明 `id`；同名显示名称、共享作用域、默认新会话和无限循环均由系统补齐。真正影响科研过程的字段解释、权限、模型准入、任务创建权与工具选择仍显式保留。

本节点的默认型号只在 `agents.yaml` 的 `deployment.defaults.model` 填写一次；`init --model` 会更新本机默认型号及模板中的模型准入名单。`coordinator` 与各核验角色绑定共同的 `reviewer_models`，执行前经过可信后端/宿主的共同准入；`explorer` 使用默认执行端型号。名单是执行资格要求，与本机型号选择分别配置。

实例私有材料仅由材料的 `scope: instance_private` 和角色读写权限表达；角色不重复列出 `private_states`。本例显式写出的 `native_*` 提示词路径、只读/写入范围、任务绑定和必读资产都有实际作用，不应为了减少行数而删除。

## 原始材料与运行提示词

固定来源为 Xean 4.5.0，提交 `26669ebb071f8fc13e8a51f66a474d7ce9af387a`，MIT 许可。`assets/upstream/` 保存原始说明、研究规则、源码摘取和许可证；`assets/provenance.json` 记录路径、字节数和 SHA-256。

原来的七份 system 提示词仍逐字保存在 `prompts/explorer.md`、`coordinator.md`、`coordinator_verify_on_solution.md`、`verifier.md`、`statement.md`、`proof.md`、`reconstruction.md`。它们含有上游工具和数据约定，因此作为保真来源保留，不参与运行。

实际角色使用独立命名的 `prompts/native_*.md`：保留科研判断、证据依赖、独立证明和不确定性处理的原始要求，把读写操作适配为原生 `state.*` 与 `task.*` 接口，并明确从绑定任务 `domain.input` 或 `domain.stage_results` 取数。这样不会让模型收到已经不存在的提交工具指令。角色还读取 `project.yaml` 中的研究问题，以及 `assets/native/state-protocol.md` 中的材料说明。

**科研判定由角色提示词完成。** 本例保留同一尝试四类检查、有效支持闭包、盲证隔离和纠正后重新盲证的科研规则，但没有移植上游的确定性接受器。框架硬保证作者身份、记录与字段权限、有效状态引用、结案必需理由和证据、任务阶段推进以及执行生命周期；数学判定、验证顺序和输入是否忠实由配置中的角色依据这些材料执行。不能把本例描述为上游程序逐函数或逐 token 等价复现。

## 任务类型与分派

`agents.yaml` 顶层声明 `tasks:`，编译生成共享的 `tasks` 材料。共 5 个任务类型，全部由 `coordinator` 通过 `task.delegate` 创建，均为 `dedicated` 分派且 `preemptible: false`：

| 任务类型 | assignee | input 字段 | result / outcomes | 说明 |
| --- | --- | --- | --- | --- |
| `exploration` | `explorer` | `problem`、`completion_criteria`、`guidance`（可选）、`turn`、`run_ref` | 无阶段 result；`done → complete`，要求实际写入的证据 | 一轮有界数学探索 |
| `review_source` | `source` | 公共核验包（见下） | 无阶段 result；`done → complete`，要求实际写入的证据 | 来源、外部结果条件与依赖检查 |
| `review_correctness` | `correctness` | 公共核验包 | 同上 | 论证、边界、反例与支撑结论检查 |
| `review_requirements` | `requirements` | 公共核验包 | 同上 | 原任务完成标准检查 |
| `blind_review` | `statement` | 公共核验包 | 三阶段：`statement → proof → reconstruction` | 第四类独立重构比较 |

公共核验包字段为：`problem`、`completion_criteria`、`note_text`、`note_summary`（可选）、`support_text`、`instruction`（可选）、`candidate_ref`、`note_ref`、`support_refs`。全部为冻结的尝试输入；`problem`/`completion_criteria` 来自 `search_runs`，不能用后续编辑的 `project.yaml` 替换。

`blind_review` 在**同一绑定任务**内依次运行三个阶段，每阶段由独立 `dedicated` 实例执行：

| 阶段 | assignee | result 字段 | outcome | 行为 |
| --- | --- | --- | --- | --- |
| `statement` | `statement` | `targets`（string 数组，至少 1 项）、`premises`（string 数组） | `ready → next: proof` | 读取完整 `domain.input`，写 READY `checks`，把精确目标与准许前提写入阶段结果 |
| `proof` | `proof` | `joint_proof`（string）、`proof_ref`（`proofs` 记录引用） | `proved → next: reconstruction` | 字段 ACL 只暴露 `problem`、`completion_criteria` 与 `domain.stage_results`；写 `proofs` 并提交独立证明 |
| `reconstruction` | `reconstruction` | 无阶段 result | `done → complete` | 读取完整 `domain.input` 与 `statement`/`proof` 阶段结果，逐目标写 `checks`，调用 `task.reply(result="done", evidence_refs=[checks...])` |

三阶段的 outcome 都要求 `require_evidence: true` 与 `evidence_must_be_written: true`。阶段推进由 `task.reply` 自动完成；`statement` 与 `proof` 不直接完成整个任务，而是提交本阶段结果并交给下一角色。

## 八个角色与科研链

| 角色 | 原生执行方式 | 科研工作 |
| --- | --- | --- |
| `explorer` | 绑定 `exploration` 任务，每轮新会话 | 读取笔记索引、核验结果和反馈，写入数学笔记并提交 `task.reply(result="done", evidence_refs=[notes...])` |
| `coordinator` | 常驻单实例，每轮新会话，不绑定具体任务 | 维护 `search_runs`，用 `task.delegate` 创建探索与核验任务，补摘要，依据独立报告采纳或驳回，结项 |
| `source` | 绑定 `review_source` 任务 | 检查来源、外部结果的条件和声明的依赖 |
| `correctness` | 绑定 `review_correctness` 任务 | 检查原论证、边界情形、反例和支撑结论 |
| `requirements` | 绑定 `review_requirements` 任务 | 判断是否满足原问题的全部完成条件 |
| `statement` | 绑定 `blind_review` 任务的 `statement` 阶段 | 提取精确目标和准许前提，建立独立盲证输入 |
| `proof` | 绑定 `blind_review` 任务的 `proof` 阶段，全新会话 | 只根据冻结题面、完成标准和阶段结果中的命题与前提独立证明 |
| `reconstruction` | 绑定 `blind_review` 任务的 `reconstruction` 阶段 | 比较原论证与独立证明；判断命题提取是否忠实，必要时要求重新提取和证明 |

前三类检查按来源、正确性、任务要求的顺序进行；遇到 `FAIL` 或 `INCONCLUSIVE` 就结束该候选的本次尝试。用于后续研究的辅助结果可以只申请来源和正确性检查；申请完成原任务的候选必须通过四类检查，其中第四类由 `blind_review` 的 `statement`、`proof`、`reconstruction` 三个角色在同一任务上依次完成。

支持关系是科研依据：未建立的生成性前提必须先检查，未独立重构的生成性祖先也要进入盲证目标。重构比较为每个目标分别写 `checks`；一个候选的 `PASS` 不能代替所有前提的检查。已独立重构的结论只能在原有条件下作为准许前提复用。外部来源记录需明确陈述、假设和出处，并经过来源与正确性检查。

本例使用原生任务链连接不同权限的角色。框架的单实例 `flow` 不切换角色身份，因此这里无需 flow YAML；`flows/README.md` 说明这一选择。

## 十一种原生材料

| 材料 | 结构 | 含义 |
| --- | --- | --- |
| `tasks` | list（编译生成） | 所有协作任务的统一材料；保存 `kind`、阶段、输入、阶段结果、证据与生命周期 |
| `notes` | graph | 完整数学笔记和依赖边；正文不可变，状态为 `unreviewed`、`verified` 或 `dead` |
| `facts` | graph | 正式采纳的数学结果，保留原笔记和支持引用 |
| `proposals` | list | 申请把精确候选写入事实图；提案 ID 同时标识验证尝试 |
| `checks` | list | 只追加的检查报告、命题提取 READY 记录和命题纠正请求 |
| `proofs` | list | 独立证明结果，仍需重构比较，不能自动视为正确 |
| `filings` | list | 缺失摘要的索引补充，不改写原笔记，也不授予正确性 |
| `review_feedback` | message_board | 关联到具体提案的驳回或需修改意见 |
| `campaign` | list | 协调者正式声明的项目完成记录 |
| `search_runs` | list | 固定原题、完成标准、轮次上限和 `verify_on_solution`，并记录运行是否结束 |
| `user_messages` | list | 框架保存的用户消息，供获得权限的角色读取 |

`goal`、`exploration_tasks`、`proof_tasks` 和 `review_tasks` 已移除；原任务调度改为 `tasks` 的五类任务。`proposals` 与 `review_feedback` 保留为 Xean 的领域沟通材料，属于普通列表与消息板，不启用 proposal 审批工作流，也不使用 `state.propose`。

笔记的 `support_refs` 使用核心 `{material,id}` 引用，是完整依赖来源；关系边不会自动生成，需要图遍历时再增加原生依赖边，方向为“依赖者 → 前提”。查询失效前提的下游时，用 `where: {"domain.support_refs": {"contains": {"material": "notes", "id": "实际前提ID"}}}` 查数组并递归读取，不能仅遍历可能缺失的边。`state.query` 可以分页、选择字段并遍历关系。修正数学内容应新建笔记和提案；撤销旧结论用状态或作废操作，避免覆盖其历史依据。

`checks` 中自称的 `kind` 不是身份凭证。协调者要同时检查系统生成的 `author.role_id`、绑定任务引用（`task_ref`，重构时还有 `proof_task_ref`）、提案引用和目标笔记；同一提案的 `PASS` 才能组成该尝试的完成依据，不能拼接多个失败尝试。依赖失效时，协调者根据图中关系处理受影响的笔记和事实。

## 权限与任务隔离

`coordinator` 读取全部材料、写入事实/提案状态/笔记状态/检查辅助材料/`campaign`/`search_runs`，并可对 `tasks` 执行 `append`/`update`；它使用 `task.delegate`、`task.set_priority`、`task.resume`、`task.cancel` 管理任务，自身不绑定任务，也不使用 `task.reply`。

其他任务角色只通过 `tasks` 的 `bound_record` 访问**当前执行绑定的那一条任务**，并通过 `task.reply` 提交本阶段结果；它们不能用普通 `state.*` 改写任务记录，也不能用已知记录 ID 读取另一条任务。`bound_record` 依据底层已准入的执行身份判定，模型无法在工具参数中声明。

- `explorer` 可写 `notes`（字段限定为正文、摘要、`support_refs`、`kind`、`task_ref`）和 `proposals`；不能写 `facts`、核验状态或提案结论。
- `source`、`correctness`、`requirements`、`statement`、`reconstruction` 只新增自己署名的 `checks`；对 `notes`、`facts`、`proposals`、`filings` 仅有字段受限的只读权限。
- `proof` 只可读绑定任务中被字段 ACL 投影出的 `problem`、`completion_criteria` 与 `domain.stage_results`；没有 `notes`、`facts`、`proposals`、`checks`、`filings`、`user_messages` 读取权。它对 `proofs` 只有自己署名的元数据读取权（`id`、`record_state`、`status`、`author`、`domain.proof_task_ref`），`joint_proof` 正文不可读；写入后由 `task.reply` 把证明引用提交为阶段结果。
- `reconstruction` 可读绑定任务的完整 `domain.input` 与 `domain.stage_results`，以及 `proofs` 的元数据；它不能读 `proofs.joint_proof` 正文，而是使用 `proof` 阶段结果中的独立证明。它写出的 `checks` 中 `task_ref` 与 `proof_task_ref` 都指向同一条 `blind_review` 任务。

`proof` 的字段隔离由 `characters/permission-limits.json` 的 `tasks.fields` 实现：`domain.stage_results` 提供 `statement` 阶段的 `targets`/`premises`，而 `domain.input` 只暴露 `problem` 与 `completion_criteria`。原始 `note_text`、`note_summary`、`support_text`、`candidate_ref`、`note_ref`、`support_refs` 以及其它任务、检查报告和证明历史都不会进入 `proof` 的可读范围。角色提示词中的“不读取其他证明”是科研纪律，字段权限才是硬边界。

## 正式采纳、反馈与结项

正式采纳使用普通写接口：协调者先复制 `domain.candidate` 的科学正文，向 `facts` 的 `domain` 加入 `proposal_ref` 后执行 `state.append`；提交后再把候选 `proposals` 设为 `accepted`，填写 `reason` 和包含事实、审查报告的 `evidence_refs`。核心校验字段、权限、状态和引用有效性，不强制候选—成果匹配或跨记录唯一性；协调者应检查可信作者、完整审查链并先查询已有成果，不能审查自己的候选。

驳回或待修订时，协调者向 `review_feedback` 追加 `record_type=message`，`entry.thread_ref` 和 `domain.proposal_ref` 均引用本次提案；结案的 `evidence_refs` 指向具体意见帖。同一提案的补充说明继续回帖，重提使用新提案的独立主题。研究者下一轮读取报告并形成新候选。撤销事实时，研究者写普通 `invalidate` 候选，`target_ref` 指向真实事实，协调者核验独立失败依据后执行 `state.invalidate`，并以 `reason`/`evidence_refs` 关联候选、报告和实际目标。`INCONCLUSIVE` 不代表证明错误，`requirements` 失败不使一个正确的局部结果失效。

`search_runs` 冻结本轮运行的原题、完整完成标准、`max_explorer_turns`（默认 10）和 `verify_on_solution`（默认 false）。协调者一次只创建一个待处理的 `exploration` 任务，等待 explorer 提交真实笔记和 `task.reply` 结果，再补齐缺失摘要、创建选中的核验任务；失败执行重试同一任务，不消耗新的科学轮次。已完成但没有可用笔记的探索任务不算科学轮次，应保留其产物并为同一轮次创建替代任务。核验队列处理完后才创建下一轮探索任务。

结项不再通过 `goal` 阶段材料或 `state.set_status` 改任务状态，而是由协调者写入 `search_runs` 的 `finished`：

- 有效解答：先写入 `campaign.accepted`（包含真实事实和检查引用），再以该 campaign 为证据把 `search_runs` 置为 `finished`，reason 为 `accepted`。
- 探索上限且无解：先处理完最后一轮核验，再以真实完成的 `exploration` 任务（`status: completed`、`domain.kind: exploration`、`domain.outcome: done`）为证据把 `search_runs` 置为 `finished`，并明确写明 `turn-limit`；不得制造 `campaign.accepted` 或假事实。

项目完成由 `search_runs` 的 `finished` 条件触发，`coordinator` 是唯一 writer。这样“找到解答”和“搜索耗尽”在材料中保持区分。

## 盲证明、重构比较与纠正

`statement` 阶段读取绑定任务的完整 `domain.input`，把精确目标写入 `targets`、把准许采用的来源结果或已重构前提写入 `premises`，并写一条 `checks`（`kind=statement`、`verdict=READY`、`task_ref`/`proof_task_ref` 指向绑定任务）。随后 `task.reply(result="ready", output={"targets": [...], "premises": [...]}, evidence_refs=[check])` 推进到 `proof` 阶段。

`proof` 角色在全新会话中只看到冻结题面、完成标准和 `domain.stage_results` 中的 `targets`/`premises`。它写 `proofs`（`proof_task_ref` 指向绑定的 `blind_review` 任务）并通过 `task.reply(result="proved", output={"joint_proof": ..., "proof_ref": proof_ref}, evidence_refs=[proof_ref])` 交接。证明允许在 `joint_proof` 中如实指出未完成部分和具体缺口；证明存在本身不代表数学通过。

`reconstruction` 角色读取完整 `domain.input` 与 `statement`/`proof` 阶段结果，逐目标核对原笔记、提取命题与独立证明。它写出的 `checks` 使用 `kind=reconstruction`，`task_ref` 与 `proof_task_ref` 都为该 `blind_review` 任务，并明确给出 `PASS`、`FAIL`、`INCONCLUSIVE` 或 `CORRECT_STATEMENT`。发现提取不忠实或夹带证明方法时，必须给出完整的 `corrected_targets` 批次并暂缓数学判定；协调者随后为同一提案创建一个新的 `blind_review` 任务，在 `instruction` 中引用纠正检查并要求重新提取与盲证。旧任务已经完成，不能重开；旧 READY、旧证明或旧比较都不能充当新批次的通过结果。纠正报告不能直接算成数学通过。

上游的 `CORRECT_STATEMENT`、`FAIL`、`INCONCLUSIVE`、`PASS` 判定规则和“支持引理不必满足原任务完成标准”等科研规则保留在 `prompts/native_reconstruction.md` 中；程序只强制任务绑定、字段隔离、引用有效性和证据写入。

## Worker 结束与继续

框架只在确认上一 worker 已退出后开启下一轮。失败 worker 没有提交科研结果时，绑定任务仍是 `pending`，确认退出后由同一任务继续；未经确认的退出不会启动替代 worker。任务阶段推进与结案统一使用 `task.reply`，科学产物先通过 `state.append` 写入并确认 committed，再提交产物引用作为证据。`evidence_must_be_written` 要求至少一条证据由本次执行实际写入；缺证据会被拒绝。

已有结果、任务状态、阶段结果和调用回执都在原生状态中可查询。未知写入结果必须等待原操作确定，不能重新制造一个提交。worker 内部怎样组织推理或恢复工具操作由执行端处理。

## 创建和运行

从框架目录安装并创建自己的配置副本：

```bash
python scripts/bootstrap.py
.venv/bin/python -m cordate init workspace/xean --template xean --model YOUR_MODEL_ID
.venv/bin/python -m cordate validate workspace/xean
.venv/bin/python -m cordate doctor workspace/xean
```

将 `YOUR_MODEL_ID` 换成所选执行端实际支持的模型，配置其认证。本例默认 Pi 执行端；也可按框架执行端文档替换执行端或通过插件宿主执行。示例中的模型名只作配置示意。

第一次启动前编辑 `workspace/xean/config/project.yaml`，写清问题、前提、符号定义和完成标准。默认问题取自上游示例：对实数 `x >= 1` 证明 `x² >= x`。正式运行中的原任务应保持稳定；新方向和意见通过任务输入或 `user_messages` 补充。

```bash
.venv/bin/python -m cordate run workspace/xean --no-auto-drive
.venv/bin/python -m cordate run workspace/xean
```

这两行分别是查看工作台和启用自动执行的启动方式，按需要选择。`agents.yaml` 可以设置执行端、实例组、模型和限额。本例所有角色默认在主节点运行：`coordinator` 为 1 个常驻实例，其他每个角色组 `max_concurrent: 1`；任务类型和阶段决定何时创建临时绑定实例。

## 与上游程序的明确差异

| 项目 | 本例的处理 |
| --- | --- |
| 科研角色、四类检查、生成性依赖、独立证明 | 在原生材料与运行提示词中保留研究规则 |
| 上游原始提示词与源码 | 固定版本逐字归档；运行提示词另存并显式适配工具和字段 |
| 原笔记、检查账本、六个专用提交/读取工具 | 使用内置 graph/list/message_board 与 `state.*` / `task.*` |
| 确定性验证顺序和接受判定 | 由协调角色和核验角色提示词执行；不移植专用策略脚本 |
| 探索与核验队列 | 统一收入编译生成的 `tasks` 材料，5 个任务类型，`blind_review` 在同一任务内三阶段推进；旧三份任务队列与 7 条材料触发器移除 |
| 目标阶段（goal）调度 | 不保留 `goal` 材料；协调者维护探索—核验—归档轮次，项目完成由 `search_runs.finished` 触发 |
| maxExplorerTurns / verifyOnSolution | `assets/research.json` 默认 10 轮与 false，冻结到 `search_runs`；只计实际产出笔记的科学轮次，先处理最后一轮核验再结束 |
| 盲证信息隔离 | 通过 `tasks` 的 `bound_record` 与字段 ACL 隐藏 provenance、原笔记、检查和其它任务，无需独立 proof task 材料 |
| 可选来源搜索和 Pi 专用运行环境 | 沿用无搜索来源检查方法，执行环境交给选定执行端 |

这些差异是把科研方法表达成框架配置后的行为边界。本例没有声称相同 token 调用序列、同样的求解成绩或已经完成真实模型科研实验。

## 验证

核对配置无业务扩展、最终 11 个材料与归档原文哈希：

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

测试覆盖完整八角色链、原生提案与事实来源、报告身份、反馈、图依赖、`blind_review` 三阶段与字段隔离（proof 只读绑定包的题面/完成标准/阶段结果，proofs 正文不可读）、纠正后新建盲证任务与全新证明实例、提案/评审 provenance、worker 失败后确认退出再继续、结项信号和不可变笔记。科学检查结果由测试执行端提供；这些测试验证接口与边界，没有用硬编码测试替代实际科研判定。

## 普通候选与执行准入

候选是普通 `proposals` 列表，用 `domain.target_material`/`action`/`target_ref`/`candidate` 表达请求；本配置使用普通 read/write 权限与 `state.append`/`state.set_status`，没有 proposal 工作流或隐藏审批器。新事实的 `domain.proposal_ref` 指向候选，结案通过 `reason`/`evidence_refs` 记录真实成果和报告。`proposals` 与 `review_feedback` 的领域语义由协调者按提示词检查；框架强制字段、权限、引用和状态约束。

协调者与各核验角色（`source`、`correctness`、`requirements`、`statement`、`proof`、`reconstruction`）绑定共同的 `reviewer_models`，执行前通过可信后端/宿主预检与共同准入才会开始；`explorer` 使用默认执行端型号。默认 `YOUR_MODEL_ID` 在项目初始化时替换，不在执行结束后根据结果决定是否有资格。

## 前提校验与任务证据

前提校验保留原 live-note 语义：新的 `notes.support_refs` 只接受 active 的 notes node，状态可为 `unreviewed` 或 `verified`，拒绝 dead；正式 `facts` 的 `support_refs` 则要求 `verified`。`source`/`correctness` 通过后协调者立即把 note 标为 `verified`，再处理 `requirements`/`blind_review`；`requirements` 失败不会把正确数学降回未核验或判死。

`exploration` 与三个 `review_*` 任务的 `done`、以及 `blind_review` 各阶段 outcome，都要求有效 `evidence_refs`；`evidence_must_be_written` 进一步要求至少一条证据由本次执行写入。检查结果先写 `checks`，独立证明先写 `proofs`，再用 `task.reply` 提交对应阶段结果与引用。不要用目标任务自己或无关记录代替成果。程序核对引用存在、权限和写入者，候选尝试、检查种类和数学支持性仍由各角色核验。
