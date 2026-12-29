# Danus 科研配置

对照基准是原项目 [frenzymath/Danus](https://github.com/frenzymath/Danus/tree/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c)，固定提交 `6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c`。原提示词、契约、技能、相关源码与 Apache-2.0 许可逐字归档，SHA-256 见 assets/upstream/manifest.json。运行稿保留原科学段落，替换存储、工具和交接方式；归档源码不执行。

## 科研流程

1. main 围绕 project.yaml 的固定题面持续做高层数学思考、文献调查、路线比较和分配；从不自行提交新事实。assignments 按实例/组/* 保存具体问题和成功标准，研究者取最新适用项。
2. worker 每轮新会话，读取方向、正式事实、共享发现、词表和反馈，按原九类方法自适应探索。粗稿在 instance_private local_memory；发现、反例与死路在 global_memory，不能当成已证前提。
3. 完整候选直接 state.propose 到 facts（或独立定义到 glossary）。没有 proposals 包装列表，没有 target_material/candidate 嵌套。候选是 proposal/pending，不能直接作为正式前提。
4. verifier 按 pending 触发，在新会话中只审绑定候选，读取必要正式前提、定义和出处；不注入主控偏好、普通用户消息或总课题题面，按本条自包含命题独立判断。先保存完整且含 proposal_revision 的 review_feedback，只有零 critical_errors 且零 gaps 才 state.set_status 晋升同 ID：事实到 verified、定义到 accepted。候选正文和作者保持，不能另复制一份事实。
5. 接受事实后，verifier 将其 definitions（原 glossary_introduces）登记回 glossary，并以 source_refs 指向该事实。后续事实精确引用共享定义。新事实可直接引入定义，无须每次先另审词表；局部变量在正文定义。登记中断由 main 的恢复检查发现，经定义提案补齐。
6. rejected/needs_revision 的候选由原作者用同 ID、当前 proposal_revision 和完整 entry 再提案；通用历史保留旧版本，旧审核不能接受新稿。共享反馈也让研究者吸收同伴失败教训。
7. main 使用 `task.delegate` 安排有界辅助探索，先在 helper_tasks 登记任务，再按需启动 helper。助手保存 helper_results 后调用 `task.reply`，附上结果引用。助手意见保持 unverified，有用意见仍交 worker 证明。已有正式事实或定义的修正通过 recheck_tasks/recheck_reports 交给同一 verifier，显式处理依赖影响。
8. 只有 main 在全部目标由当前有效事实及依赖支持、必要复查结束后写 project_status completion。任务结束和执行退出都不等于项目完成；论文写作、排版和对外发布未自动启用。

Danus 全部角色每轮必读上游通用词表；main 必读 assets/project/GLOSSARY.json，非空种子逐条查重后提案，空 {} 合法。数学工作完全使用文本推理，所有角色和 helper 均禁止程序数学，包括小型检验。

## 权限和状态映射

网页默认展示事实图谱（`facts`）、全局记忆（`global_memory`）和审核反馈（`review_feedback`），对应上游网页的 Fact Graph、Global Memory、verification 频道及审核统计。[原面板实现](https://github.com/frenzymath/Danus/blob/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c/danus/observability/static/app.js)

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

main 通过框架已有 session.resume 连续思考，worker/helper/verifier 仍用新会话。OPERATOR.md 和普通用户消息只提供给 main，必要指令通过分配或明确专家指导传递；审核者不接收主控的思路。

没有移植上游数据库、CLI、BM25/seen 缓存、进程管理器、验证服务或时钟守护进程。main 每轮做控制复盘，恢复和重要变化时做宏观审计；不宣称严格复现 30 分钟/4 小时的唤醒时序。符号完整性、词表登记、科学审查与依赖闭包是明确角色职责；schema、权限、版本、同 ID 晋升和真实引用由程序强制。没有把受控测试说成真实数学推理复现。

## 使用与验证

在框架根目录运行：

```bash
python scripts/bootstrap.py
.venv/bin/python -m pip install -e profiles
.venv/bin/python -m cordate init workspace/danus --template danus
.venv/bin/python -m cordate validate workspace/danus
.venv/bin/python -m cordate doctor workspace/danus
```

配置执行端认证并填写 project.yaml 与 OPERATOR.md 后即可运行。课题采用后的完整方案位于 `agent-profiles/<方案标识>/`，研究状态位于 `research-state/<方案标识>/`；不要把新 schema 直接覆盖旧运行数据库。新建课题继承新默认模板，旧课题按 [上游行为核对与迁移](../../docs/upstream-profile-fidelity.md) 显式处理。

tests/test_factgraph_profiles.py、test_research_state_repairs.py、test_upstream_profile_fidelity.py 使用真实 Node/Runtime/SQLite/工具权限，覆盖审核、版本修订、定义回流、跨实例复用、辅助任务、完成与隔离；科学决定是受控输入，未调用真实模型。

默认有 7 个常驻 worker，`workers` 组 3 个，思考程度为 `high`。`workers_xhigh` 组 4 个，思考程度为 `xhigh`。主控另有 1 个常驻实例，helper 的本机触发并发上限为 2。每条待审提案分配一个审核名额，不同提案可以并行审核。[上游审核服务](https://github.com/frenzymath/Danus/blob/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c/danus/verify/service.py#L44) main 在主节点，worker/verifier/helper 可在参与节点。[上游创建课题的默认人数与档位](assets/upstream/danus/docs/cli-and-tools.md)

新课题默认通过 Pi 使用 `gpt-6.2-astra`。verifier 通过 Codex 独立绑定 `gpt-6.2-astra`；审核准入名单见 [agents.yaml](agents.yaml)。

本模板采用目标阶段调度。协调岗位须先切到对应阶段再派发任务，在最终验收阶段保存本模板原有的结项记录；成功提交时，工作台同时确认 complete 并记录验收引用。各岗位与允许的退回路径见本目录的 states/goal.yaml、角色权限及[内置模板阶段表](../../docs/reference-profiles.md#内置模板的阶段退回与最终验收)。
