# Pharos 科研配置

新课题默认通过 Codex App Server 使用 `gpt-6.2-astra`，共享思考档位为 `max`。各角色的思考档位依据归档的[上游配置说明](assets/upstream/pharos/docs/configuration.md)和[初始化源码](assets/upstream/pharos/pharos/execution/scaffold.py)。加载时显示实际设置。可在课题运行设置或科研工作台插件会话中调整。


对照基准是原项目 [frenzymath/Pharos](https://github.com/frenzymath/Pharos/tree/aa0b72e4a7211311a3156ef7d993cd3be9f57445)，固定提交 `aa0b72e4a7211311a3156ef7d993cd3be9f57445`。原提示词、契约、技能、相关源码与 Apache-2.0 许可逐字归档，SHA-256 见 assets/upstream/manifest.json。运行稿保留原科学段落，替换存储、工具和交接方式；归档源码不执行。

审核者的新会话先列出文件入口和本次有效的材料、字段与状态转换，再给出五项角色说明和已绑定的单条候选。可以在 Cordate 源码文档的 `docs/pharos-verifier-session.md` 查看完整实测消息，`docs/pharos-verifier-resume.md` 查看测试配置开启续接后的新增消息。

## 科研流程

1. main 围绕 project.yaml 的固定题面持续做高层数学思考、文献调查、路线比较和分配；从不自行提交新事实。assignments 按实例/组/* 保存具体问题和成功标准，研究者取最新适用项。
2. worker 每轮新会话，读取方向、正式事实、共享发现、词表和反馈，按原九类方法自适应探索。粗稿在 instance_private local_memory；发现、反例与死路在 global_memory，不能当成已证前提。
3. 完整候选直接 state.propose 到 facts（或独立定义到 glossary）。没有 proposals 包装列表，没有 target_material/candidate 嵌套。候选是 proposal/pending，不能直接作为正式前提。
4. verifier 按 pending 触发，在新会话中只审绑定候选，读取必要正式前提、定义和出处；不注入主控偏好、普通用户消息或总课题题面，按本条自包含命题独立判断。先保存完整且含 proposal_revision 的 review_feedback，只有零 critical_errors 且零 gaps 才 state.set_status 晋升同 ID：事实到 verified、定义到 accepted。候选正文和作者保持，不能另复制一份事实。
5. 接受事实后，verifier 将其 definitions（原 glossary_introduces）登记回 glossary，并以 source_refs 指向该事实。后续事实精确引用共享定义。新事实可直接引入定义，无须每次先另审词表；局部变量在正文定义。登记中断由 main 的恢复检查发现，经定义提案补齐。
6. rejected/needs_revision 的候选由原作者用同 ID、当前 proposal_revision 和完整 entry 再提案；通用历史保留旧版本，旧审核不能接受新稿。共享反馈也让研究者吸收同伴失败教训。
7. main 通过 helper_tasks 持续安排有界辅助探索，helper_results 始终 unverified；有用意见仍交 worker 证明。已有正式事实或定义的修正通过 recheck_tasks/recheck_reports 交给同一 verifier，显式处理依赖影响。
8. 只有 main 在全部目标由当前有效事实及依赖支持、必要复查结束后写 project_status completion。任务结束和执行退出都不等于项目完成；论文写作、排版和对外发布未自动启用。

Pharos 用 expert_guidance 保存用户指令原话与当前忠实摘要（含指定论文和禁用出处），用 checkpoints 保存九节完整科研复盘。main 恢复时读最新指导、路线和检查点。每位 worker 用自己的首份轮报开题，后续逐轮回帖，更正也追加在同一主题。主控按作者和发布时间取最新轮报。worker 不读检查点或主控路线板，只读自己的 worker_reports；必要方向由 assignments 传入。helper 可读取实际 route_board/worker_reports，完成主控指定的证据摘要。只有 worker 的 custom.polynomial_probe 可做有界精确多项式运算；它不是任意程序或完整上游 compute。

## 权限和状态映射

上游通过进展报告和项目文件向研究者展示进展。网页默认展示事实图谱（`facts`）、路线板（`route_board`）和检查点（`checkpoints`），对应报告引用的事实以及供读者查阅的路线与复盘。[上游操作指南](https://github.com/frenzymath/Pharos/blob/aa0b72e4a7211311a3156ef7d993cd3be9f57445/docs/operating-guide.md#read-progress-and-prepare-a-paper)

| 原项目内容 | 原生配置 | 约束 |
| --- | --- | --- |
| fact_submit / fact graph | facts graph + propose + set_status | worker read/propose；verifier 按绑定提案取得正式写权，执行前核对模型 |
| 项目 glossary / glossary_introduces | glossary + facts.definitions/glossary_refs | 审核后登记，后续精确引用，不覆写旧定义 |
| gm_add/search/get | global_memory + state.append/query/get | 共享认知，判断状态可演变，不是真理 |
| 本人工作笔记 | instance_private local_memory | 其它实例不可读 |
| TASK.md / 方向指导 | assignments；Danus 另有 master_guidance | 最新适用项，不重写固定题面 |
| speculative subagents | helper_tasks → helper → helper_results | 有界新会话，无事实写权/提案权，不嵌套派发 |
| 审查报告 / verify logs | review_feedback | summary、critical_errors、gaps 必填，保留版本和位置 |
| 外部出处与书目更正 | sources / corrects | 原文版本可追溯，纯书目修正不更换事实 ID |
| 前提撤销与更正 | recheck_tasks / recheck_reports | 同一审查者检查完整依赖，无后台自动科学级联 |
| 成果与完成 | project_status | 仅 main，引用有效事实且覆盖全部题面 |

facts.predecessors 是完整依赖声明，graph_links 在网页从它派生 incoming 显示关系；state.query 的 relation 只遍历实际 edge。无需为了网页重复造边，科学影响检查用 predecessors contains 递归查询。查询失效影响仍检查引用字段及传递闭包，不能只信一个 verified 标签。

## 工具与边界

全部科研状态使用统一 state.*，deployment.extensions 为空。custom.read_asset 仅读取配置允许的原文/资料，不提供任意文件访问。保留脚本的必要性与副作用：

- tools/scripts/theorem_search.py：实际请求 Matlas 外部数学检索；状态材料不能自行发 HTTP。输入查询，输出真实服务结果，不写状态。未配置 MATLAS_URL 或请求失败明确返回错误，不能解释成没有定理。
- tools/scripts/polynomial_probe.py：Python 标准库 Fraction 做精确有理数多项式展开、点值、有限整数网格检验；状态配置不能执行代数计算。输入受限多项式和有限范围，输出结果，无网络或状态副作用。worker 保存实际问题、参数、结果与局限到 computations；有限检验不证明全域结论。

main 通过框架已有 session.resume 连续思考，worker/helper/verifier 仍用新会话。OPERATOR.md 和普通用户消息只提供给 main，必要指令通过分配或明确专家指导传递；审核者不接收主控的思路。

没有移植上游数据库、CLI、BM25/seen 缓存、进程管理器、验证服务或时钟守护进程。main 每轮做控制复盘，恢复和重要变化时做宏观审计；不宣称严格复现 30 分钟/4 小时的唤醒时序。符号完整性、词表登记、科学审查与依赖闭包是明确角色职责；schema、权限、版本、同 ID 晋升和真实引用由程序强制。没有把受控测试说成真实数学推理复现。

## 使用与验证

在框架根目录运行：

```bash
python scripts/bootstrap.py
.venv/bin/python -m pip install -e profiles
.venv/bin/python -m cordate init workspace/pharos --template pharos
.venv/bin/python -m cordate validate workspace/pharos
.venv/bin/python -m cordate doctor workspace/pharos
```

核对预设模型，配置执行端认证、project.yaml 与 OPERATOR.md，再运行。课题采用后的完整方案位于 `agent-profiles/<方案标识>/`，研究状态位于 `research-state/<方案标识>/`；不要把新 schema 直接覆盖旧运行数据库。新建课题继承新默认模板，旧课题按 [上游行为核对与迁移](../../docs/upstream-profile-fidelity.md) 显式处理。

tests/test_factgraph_profiles.py、test_research_state_repairs.py、test_upstream_profile_fidelity.py 使用真实 Node/Runtime/SQLite/工具权限，覆盖审核、版本修订、定义回流、跨实例复用、辅助任务、完成与隔离；科学决定是受控输入，未调用真实模型。

主控单独配置 1 个常驻实例，思考档位为 `ultra`。7 个常驻 worker 分为两组，`workers` 组 3 个使用 `xhigh`，`workers_max` 组 4 个使用 `max`。verifier 和 helper 默认继承共享档位 `max`，helper 本机触发并发上限为 2。每条待审提案分配一个审核名额，不同提案可以并行审核。[上游审核服务](https://github.com/frenzymath/Pharos/blob/aa0b72e4a7211311a3156ef7d993cd3be9f57445/pharos/verify/service.py#L41) main 和 verifier 在主节点运行，worker 和 helper 可在参与节点运行。[上游初始化源码](assets/upstream/pharos/pharos/execution/scaffold.py)

本模板采用目标阶段调度。协调岗位须先切到对应阶段再派发任务，在最终验收阶段保存本模板原有的结项记录；成功提交时，工作台同时确认 complete 并记录验收引用。各岗位与允许的退回路径见本目录的 states/goal.yaml、角色权限及[内置模板阶段表](../../docs/reference-profiles.md#内置模板的阶段退回与最终验收)。
