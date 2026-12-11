# v0.21 科研状态完整性修补

本文保留此前修补背景；提案权限、Danus/Pharos 词表回流与审核操作已由 [上游行为核对与迁移](upstream-profile-fidelity.md) 更新。下文描述的普通 proposals 包装列表、可选种子与 read/write 限制不是这两个模板的现行接口。

依据用户上传的 v0.20.0 与 2026-11-12 审计，补齐遗漏的科研材料生命周期。主体仍是七个模块、原生 graph/list/message_board、read/write 两种权限和八个 state 工具；六个科研案例不加载项目控制器。原始归档及许可证不改写。

## 审计发现与实际改动

| 审计项 | 当前实现 | 保证与限制 |
| --- | --- | --- |
| A01 公共词表仅存在于静态资产 | Danus/Pharos 新增共享 glossary；候选列表允许 glossary 目标；verifier 读写，研究者读；事实保存 glossary_refs | 精确记录引用保留定义版本。定义审查不能自动证明对象存在或唯一。局部变量仍在 facts.definitions 中 |
| A02 记忆缺少判断状态 | global_memory 配置 unverified/supported/challenged/refuted/withdrawn，理由及必要证据；worker 只改本人记录，main 可整理 | 判断可以演变，正文不变；supported 不等于正式 verified 事实 |
| A03 书目修正导致数学事实换 ID | 独立 sources；facts.source_refs；追加 sources.corrects 勘误 | 纯书目更正不修改事实及后继。旧引用不自动转向新内容；实质科学内容变化需复查 |
| A04 无产物也能结束任务 | Pharos helper、Xean 检查/盲证、Virtual Lab 发言/会议、SciAgents 工作项均配置 done.evidence_refs | 程序检查非空、存在及权限；匹配本任务和科学支持性仍由角色核验。STORM 原有要求保留 |
| A04 审核报告可以省略 | review_feedback 将 summary/critical_errors/gaps 扁平化为必填字段 | summary 非空，后两项是字符串数组，空数组与缺失分开。数学正确性仍是审核职责 |
| A05 失效影响交接过于隐含 | 新增普通 recheck_tasks/recheck_reports；每项复查分配一个 verifier 名额；main/worker 发现变化后发布任务 | 没有后台自动科学级联。原事实失效与后继实际标记之间可能有窗口，消费者须检查完整依赖 |
| A05 新事实能引用已失效直接前提 | 一个可选通用字段 reference_where；facts.predecessors 要求 active/verified，glossary_refs 要求 active | 在实际状态提交时检查直接引用，所有确认节点重查；不验证证明或传递闭包 |
| A06 证据粒度及定位 | VL 文献逐篇/片段保存，查询另进 retrievals；STORM/SciAgents 增加可选定位、版本、采集时间和片段类别 | 不强迫补未知字段，不把摘要/搜索片段当全文，也不把记录创建时间冒充采集时间 |
| A07 Pharos 只有计算方法指令没有实际工具 | 配置自带 polynomial_probe.py 和工具文档；worker 记录 computations | 只覆盖精确有理数多项式展开、点值和有限网格，不是完整 CAS/任意代码或上游资源管理。Danus 仍为纯文本数学 |

## 数学材料怎样关联

- `facts`：命题、证明、局部定义、直接事实前提、公共定义引用和出处引用。
- `glossary`：symbol、definition，以及必要时的 namespace/source_refs。相同符号不同语境是不同条目，不能覆盖。
- `sources`：最少 citation；需要时再加 url/locator/version/excerpt/excerpt_kind/retrieved_at。
- `sources.corrects`：指向被补正的原出处。用 `state.query` 查询该反向关系，原事实仍引用其原来的版本。
- `proposals`：普通候选列表，不引入提案权。新定义先以 target_material=glossary 审核，取得真实记录 ID 后，事实候选再引用它。
- `recheck_tasks`：source_ref、reason 和已知 affected_refs。没有要求模型提供不可见的内部数据库版本。
- `recheck_reports`：报告与具体任务、变化来源、检查范围和实际处置关联。

词表不是所有变量的登记册。共同复用的定义才写 glossary，短期局部记号写当前证明即可。Danus 的 GLOSSARY.json 保留为可选初始输入；运行权威数据是共享 glossary，而不是不断覆盖该 JSON。

审核通过时先保存包含全部检查字段的报告，再执行对应普通状态变更；实际 committed 后才结案。一次反馈已写入并不意味着目标变更成功，更不能把 pending/unknown 当成可以重新生成同一结果的许可。

## 失效复查的明确路径

1. main/worker 每轮查看失效事实、needs_review 结论及定义/出处的重要修订；查询已有 recheck_tasks，避免无依据的重复工作。
2. 将本次变化及已知影响追加成 pending 任务。来源可以是作废事实、被替换定义或实质内容修订。
3. 已有触发器给 verifier 产生一个名额。它与普通候选审核使用同一角色的模型政策，各项任务独立承接。
4. verifier 读取绑定任务，但可以查询 facts 全集；同时沿 predecessors、glossary_refs、source_refs 与辅助图边查找，并分页追踪传递后继。
5. 对实际受影响结论执行 needs_review 或作废。新证明仍走新的普通候选，不把“复查结束”解释成“重新证明”。
6. 处置 committed 后保存报告，附实际结果引用，将复查任务标记 accepted。这里 accepted 表示这项复查请求处理完毕，后继可以仍是 needs_review。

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

Pharos 的配置工具 `custom.polynomial_probe` 使用 Python 标准库 Fraction 计算，不执行用户代码，不调用模型或外部服务，不直接读写研究状态。

- `expand`：给出有理数系数多项式的有限乘积，输出精确系数。
- `evaluate`：输出给定有理点的精确值。
- `grid_check`：在明确整数网格上检查与零的关系；stop 不包含，返回检查点数及首个反例。

例如 x(x-1) 在一段整数网格上均非负，但 x=1/2 给出 -1/4。工具输出不能把有限整数检验推广成对所有实数的证明。worker 用 computations 保存问题、方法、真实输入、结果与局限。verifier 默认不暴露此工具，仍要求自包含书面论证；没有移植 systemd、资源隔离、网页或论文排版系统。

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
4. 旧 verification_report 的 summary/critical_errors/gaps 转为当前必填字段；缺少报告时不能凭空补“检查通过”。
5. VL 旧 sources.articles 拆为逐篇来源，并建立 retrievals 查询记录；旧发言的引用由操作者明确转换。
6. 不自动重新派发旧任务、不清空预算、不继承旧模型授权。实际研究是否恢复，由操作者决定。

本包未提供自动数据迁移器，避免在不能确认数学关系和旧数据完整性的情况下静默转换。新建项目和安装模板已同步；启用材料内提案的配置另有 propose 权限及 state.propose 工具。

## 验证依据

新测试见 `tests/test_research_state_repairs.py`，原案例测试中的合法完成路径也改为真实附带产物。包含实际 SQLite/Runtime/工具调用和两个内存传输节点的确认协议测试。使用受控科研输出，而非真实 LLM 数学推理。

本版可复现的测试数量、跳过项、实际依赖、安装验证和限制以 [verification.md](verification.md) 为准；上版 JSON 证据单独保存在 history，未将旧的 317 全通过结果冒充本次结果。

本轮覆盖科研状态审计缺口；之前独立提供的 worker 运行概览补充包及“列出全部默认项”的模板，不属于本轮已合入功能，不能仅凭本包版本号认为它们已完成。


`reference_where.status` 可为精确字符串或非空允许列表，例如 `[unreviewed, verified]`，可保留探索阶段的未核验依赖而拒绝 dead。其它条件仍是精确字符串；引用字段不可读仍统一拒绝，写入时在当前确认头检查。这不是传递级联算法，历史正文不改写。
