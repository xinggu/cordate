# v0.21 科研状态完整性修补

本文保留 v0.21 科研状态完整性修补的历史背景。**当前 Danus、Pharos、`pharos-simple`、Xean、Virtual Lab、STORM、SciAgents、Aletheia、`software_team`、`film_crew`、`public_opinion`、`paper-simplification` 与 `paper-handoffs` 均已迁到任务协作模型**：`tasks` 是唯一协作对象，项目完成由 `project.completion` 的 `where` 条件判定。Danus、Pharos、`pharos-simple` 的 `facts` 只存已验证事实（无 proposal）、`glossary` 只存 accepted 定义，报告保存在任务阶段结果中，已删除 `assignments`、`goal`、`helper_tasks`、`helper_results`、`recheck_tasks`、`recheck_reports`、`review_feedback`、`local_memory`（`pharos-simple` 另将 `conjecture_tasks` 合并进 `tasks`）。Xean 删除 `goal`/`exploration_tasks`/`proof_tasks`/`review_tasks`，保留普通 `proposals`/`review_feedback` 领域材料；Virtual Lab 删除 `goal`/`turn_tasks`；STORM 与 SciAgents 删除 `goal`/`work_items`；Aletheia 删除 `goal`/`work`；团队与论文模板删除旧 `goal`/`states/tasks.yaml`/`workflow` 与触发器。下文关于旧 proposal、review_feedback、helper_tasks、recheck_tasks 的现行描述只适用于**尚未迁移的核心 `research`/`api` 等模板或自定义旧配置**；各任务模板的实现见各模板 README 与 [上游行为核对与迁移](upstream-profile-fidelity.md)。

依据用户上传的 v0.20.0 与 2026-11-12 审计，补齐遗漏的科研材料生命周期。主体仍是七个模块、原生 graph/list/message_board、read/write/propose 权限和 state 工具；v0.21 记录时的六个科研案例不加载项目控制器，当前模板清单见 [参考配置指南](reference-profiles.md)。原始归档及许可证不改写。

## 审计发现与实际改动

| 审计项 | 当前实现 | 保证与限制 |
| --- | --- | --- |
| A01 公共词表仅存在于静态资产 | Danus、Pharos、`pharos-simple` 的 glossary 只存 accepted 定义，事实 `definitions` 通过后由 verifier 回流，独立定义走 `review_definition` 任务；未迁移的自定义旧配置仍可用共享 glossary + proposal | 精确记录引用保留定义版本。定义审查不能自动证明对象存在或唯一。局部变量仍在 facts.definitions 中 |
| A02 记忆缺少判断状态 | global_memory 配置 unverified/supported/challenged/refuted/withdrawn，理由及必要证据；worker 只改本人记录，main 可整理 | 判断可以演变，正文不变；supported 不等于正式 verified 事实 |
| A03 书目修正导致数学事实换 ID | 独立 sources；facts.source_refs；追加 sources.corrects 勘误 | 纯书目更正不修改事实及后继。旧引用不自动转向新内容；实质科学内容变化需复查 |
| A04 无产物也能结束任务 | 已迁移任务模板通过 `tasks` 的结果合同和 outcome 证据要求约束：Danus/Pharos 的 helper/research/审核、Xean 的检查与 `blind_review` 三阶段、Virtual Lab 的 `turn` 引用、STORM 的 `summary` + `done` 证据、SciAgents 的 `output_ref`、Aletheia 的 `candidate_ref`/`review_ref`、团队模板的 `delivery`/证据、论文模板的阶段结果；`done`/`accepted` 均不能缺产物 | 程序检查结果字段、`require_evidence`/`evidence_must_be_written`、非空证据及权限；匹配本任务和科学支持性仍由角色核验 |
| A04 审核报告可以省略 | 任务模板的 `review_*` 结果合同要求 summary/critical_errors/gaps；旧模板 review_feedback 同样扁平化必填字段 | summary 非空，后两项是字符串数组，空数组与缺失分开。数学正确性仍是审核职责 |
| A05 失效影响交接过于隐含 | Danus、Pharos、`pharos-simple` 统一用 `recheck` 任务，由 verifier 用通用 state 工具处置并在任务结果记录；当前参考模板中已无 `recheck_tasks`/`recheck_reports` 材料 | 没有后台自动科学级联。原事实失效与后继实际标记之间可能有窗口，消费者须检查完整依赖 |
| A05 新事实能引用已失效直接前提 | 一个可选通用字段 reference_where；facts.predecessors 要求 active/verified，glossary_refs 要求 active | 在实际状态提交时检查直接引用，所有确认节点重查；不验证证明或传递闭包 |
| A06 证据粒度及定位 | VL 文献逐篇/片段保存，查询另进 retrievals；STORM/SciAgents 增加可选定位、版本、采集时间和片段类别 | 不强迫补未知字段，不把摘要/搜索片段当全文，也不把记录创建时间冒充采集时间 |
| A07 Pharos 只有计算方法指令没有实际工具 | 配置自带 polynomial_probe.py 和工具文档；worker（`pharos-simple` 另含数值/反驳/从属/独立研究岗位）记录 computations | 只覆盖精确有理数多项式展开、点值和有限网格，不是完整 CAS/任意代码或上游资源管理。Danus 仍为纯文本数学；helper/verifier 不执行计算 |

## 数学材料怎样关联

- `facts`：命题、证明、局部定义、直接事实前提、公共定义引用和出处引用。
- `glossary`：symbol、definition，以及必要时的 namespace/source_refs。相同符号不同语境是不同条目，不能覆盖。
- `sources`：最少 citation；需要时再加 url/locator/version/excerpt/excerpt_kind/retrieved_at。
- `sources.corrects`：指向被补正的原出处。用 `state.query` 查询该反向关系，原事实仍引用其原来的版本。
- `proposals`（未迁移核心模板或 Xean 的普通领域材料）：Xean 的 `proposals` 只是普通候选列表，不启用 proposal 审批；核心旧模板可以声明材料内提案。Danus、Pharos、`pharos-simple` 不使用 proposal：候选位于 `review_fact` 任务输入，定义位于 `review_definition` 任务或事实 `definitions`。
- `recheck_tasks` / `recheck_reports` 已从当前参考模板移除；Danus、Pharos、`pharos-simple` 统一使用 `recheck` 任务，报告保存在任务阶段结果中，verifier 用通用 `state.set_status`/`state.invalidate`/`state.replace` 实际处置。

词表不是所有变量的登记册。共同复用的定义才写 glossary，短期局部记号写当前证明即可。Danus 的 GLOSSARY.json 保留为可选初始输入；main 对其中的缺失定义创建 `review_definition` 任务，通过后由 verifier 写 glossary，运行权威数据是共享 glossary，而不是不断覆盖该 JSON。

对未迁移核心模板的材料提案流程，审核通过时先保存包含全部检查字段的报告，再执行对应普通状态变更；实际 committed 后才结案。所有已迁移任务模板的正式结果和阶段结果由角色先用通用 `state.*` 写入并确认 committed，再用 `task.reply` 提交阶段结果与 `evidence_refs`；Danus、Pharos、`pharos-simple` 的 verifier 负责写 facts/glossary，不通过只回复 needs_revision/rejected 报告，不写正式材料。一次报告或任务提交并不意味着未写入的修改已经成功。

## 失效复查的明确路径

1. main/worker 每轮查看失效事实、needs_review 结论及定义/出处的重要修订；任务模板查询已有 `tasks`，避免无依据的重复工作。
2. 将本次变化及已知影响创建成复查任务。来源可以是作废事实、被替换定义或实质内容修订。Danus、Pharos、`pharos-simple` 创建 `recheck` 任务（含 `source_ref`、`reason`、可选 `action`/`candidate`/`requested_status` 与 `affected_refs`）。
3. verifier 由复查任务独立承接（任务模板通过 dedicated 任务派发），与普通候选审核使用同一角色的模型政策。
4. verifier 读取绑定任务，但可以查询 facts 全集；同时沿 predecessors、glossary_refs、source_refs 与辅助图边查找，并分页追踪传递后继。
5. 对实际受影响结论执行 needs_review 或作废。新证明仍走新的普通候选，不把“复查结束”解释成“重新证明”。
6. 处置 committed 后以 `task.reply` 保存 `outcome/report/affected_refs/result_refs` 并附实际结果引用。`done`/accepted 表示这项复查请求处理完毕，后继可以仍是 needs_review。

发现工作是配置中的 main/worker 科研职责，不是一个未声明的后台算法。若它们漏查，框架不会宣称已完成全部失效传播。普通用户需要严格、自动递归闭包保证时，须另行明确通用需求，不能靠虚构的测试宣称已经具备。

## 为什么只增加一项核心能力

`reference_where` 是可选的直接引用写入前置条件。例如：

```yaml
predecessors:
  type: array
  items: record_ref
  description: 完整的直接事实前提。
  reference_where:
    material: facts
    record_state: active
    status: verified
```

支持 material/record_type/record_state/status 的精确匹配，status 另可用非空字符串列表表达允许状态集合，不引入表达式语言。省略条件的引用保持既有语义，历史审核报告仍能引用作废记录。引用条件使用实际确认头，避免只在模型开始时检查一次。条件字段被权限隐藏时也拒绝，避免通过写入结果探测隐藏状态。

既有事实不会因父记录变化自动重写。conditions 不自动清除既有后继标签、不自动否定命题、不补发模型资格。读写、模型执行前准入和任务绑定继续在原入口执行。

报告采用扁平必填字段、结案采用已有 status_requirements，因此无需再增加嵌套科学报告校验器、审核引擎或专用提案接口。

## 科研计算的实际边界

Pharos 与 `pharos-simple` 的配置工具 `custom.polynomial_probe` 使用 Python 标准库 Fraction 计算，不执行用户代码，不调用模型或外部服务，不直接读写研究状态。

- `expand`：给出有理数系数多项式的有限乘积，输出精确系数。
- `evaluate`：输出给定有理点的精确值。
- `grid_check`：在明确整数网格上检查与零的关系；stop 不包含，返回检查点数及首个反例。

例如 x(x-1) 在一段整数网格上均非负，但 x=1/2 给出 -1/4。工具输出不能把有限整数检验推广成对所有实数的证明。worker（及 `pharos-simple` 获准的数值/猜想岗位）用 computations 保存问题、方法、真实输入、结果与局限。verifier 与 helper 不暴露此工具，仍要求自包含书面论证；没有移植 systemd、资源隔离、网页或论文排版系统。

## 迁移与使用

这是科研模板 schema 的实质变更，**不要把新 YAML 直接覆盖已有运行数据库**。加载器会拒绝已有字段类型/条件的不兼容改变；旧工作目录及数据不会被自动改写。

建议保留旧工作目录，只读导出需要的材料，用新模板创建项目：

```bash
python scripts/bootstrap.py
.venv/bin/python -m cordate init workspace/danus-new --template danus --model YOUR_ACTUAL_MODEL_ID
.venv/bin/python -m cordate validate workspace/danus-new
```

必要导入顺序及人工核验：

1. 将真实书目或证据拆为 sources；将旧 facts.external_refs 映射为真实来源记录。保留旧 ID 到新 ID 的映射，不让模型猜造引用。
2. 将项目公共定义审核后建立 glossary；局部定义保留在原证明中。
3. 对当前仍可用的前提，按依赖顺序审核导入事实并重写引用；旧失效证明可以先作为历史研究记录保存，而不是强行写成新的 verified 事实。
4. 旧 verification_report 的 summary/critical_errors/gaps 转为当前必填字段；任务模板的审核报告保存在 `review_*` 任务结果；缺少报告时不能凭空补“检查通过”。
5. VL 旧 sources.articles 拆为逐篇来源，并建立 retrievals 查询记录；旧发言的引用由操作者明确转换。
6. 不自动重新派发旧任务、不清空预算、不继承旧模型授权。实际研究是否恢复，由操作者决定。

本包未提供自动数据迁移器，避免在不能确认数学关系和旧数据完整性的情况下静默转换。新建项目和安装模板已同步；未迁移的核心 `research`/`api` 等模板仍可启用材料内提案（propose 权限及 `state.propose` 工具），全部已迁移任务模板不开放 `propose`，改为任务输入/结果合同、`task.reply` 提交，并由具备写权限的角色通过通用 `state.*` 写入正式材料。

## 验证依据

新测试见 `tests/test_research_state_repairs.py`，原案例测试中的合法完成路径也改为真实附带产物。包含实际 SQLite/Runtime/工具调用和两个内存传输节点的确认协议测试。使用受控科研输出，而非真实 LLM 数学推理。

本版可复现的测试数量、跳过项、实际依赖、安装验证和限制以 [verification.md](verification.md) 为准；上版 JSON 证据单独保存在 history，未将旧的 317 全通过结果冒充本次结果。

本轮覆盖科研状态审计缺口；之前独立提供的 worker 运行概览补充包及“列出全部默认项”的模板，不属于本轮已合入功能，不能仅凭本包版本号认为它们已完成。


`reference_where.status` 可为精确字符串或非空允许列表，例如 `[unreviewed, verified]`，可保留探索阶段的未核验依赖而拒绝 dead。其它条件仍是精确字符串；引用字段不可读仍统一拒绝，写入时在当前确认头检查。这不是传递级联算法，历史正文不改写。
