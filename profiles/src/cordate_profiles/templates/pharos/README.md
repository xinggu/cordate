# Pharos 科研配置

新课题默认通过 Codex App Server 使用 `gpt-6.2-astra`，共享思考档位为 `max`。各角色的思考档位依据归档的[上游配置说明](assets/upstream/pharos/docs/configuration.md)和[初始化源码](assets/upstream/pharos/pharos/execution/scaffold.py)。加载时显示实际设置，可在课题运行设置或科研工作台插件会话中调整。

对照基准是原项目 [frenzymath/Pharos](https://github.com/frenzymath/Pharos/tree/aa0b72e4a7211311a3156ef7d993cd3be9f57445)，固定提交 `aa0b72e4a7211311a3156ef7d993cd3be9f57445`。原提示词、契约、技能、相关源码与 Apache-2.0 许可逐字归档，SHA-256 见 `assets/upstream/manifest.json`；归档源码不执行。运行稿 `prompts/native_*.md` 保留原科学段落，替换存储、工具和交接方式，详见 [ADAPTATION.md](ADAPTATION.md) 与 [上游行为核对](../../docs/upstream-profile-fidelity.md)。

## 任务化科研流程

1. main 围绕 `project.yaml` 的固定题面持续做高层数学思考、文献调查、路线比较和任务分配；在续接会话、`route_board` 与 `checkpoints` 中维护目标和路线，不自行提交新事实，也不直接写 facts/glossary。
2. main 用 `task.delegate` 创建 `research` 任务交给常驻 worker；worker 读取绑定任务、正式事实、共享发现、词表与本人轮报，按原九类方法自适应探索。粗略草稿写入实例私有 `workspace.*` 文件；发现、反例与死路写入 `global_memory`。
3. worker 形成完整事实候选后创建 `review_fact` 任务，把 `statement`、`proof`、`predecessors`、`definitions`、`glossary_refs`、`source_refs` 放入任务输入；不会再出现 facts `proposal`、`review_feedback` 或 `state.propose`。
4. verifier 由运行器按任务冷启动，只读绑定的审核/复查任务、正式事实、已接受词表、真实出处和专家禁用出处指导；不读取主控偏好、普通用户消息、路线板、检查点、worker 报告或计算结果。它按顺序逐条核验；只有零 `critical_errors` 且零 `gaps` 才用普通 `state.append` 写入正式事实，随后把事实新引入的长期定义登记到 `glossary`，再以 `task.reply(accepted, output=完整报告, evidence_refs=[实际写入记录])` 结案。
5. 定义审核由 `review_definition` 任务承担：通过后 verifier 写 `glossary` 并回复完整报告；退回则不写。worker 创建新的完整审核任务来提交修订稿，旧任务保留为历史。
6. main 用 `helper` 任务持续安排有界辅助探索：helper 在独立实例中返回 `evidence_status=unverified` 的报告，不能写 facts/glossary，也不能代替 worker 证明。有用意见转换成 `research` 任务。
7. 已有正式事实或定义失效、被实质修正或出处变化时，通过 `recheck` 任务交给 verifier。verifier 查完整依赖闭包，用普通 `state.*` 实际处置受影响记录，把 `outcome/report/affected_refs/result_refs` 写入任务结果；没有隐藏的自动科学级联。
8. 只有 main 在全部目标由当前有效事实及依赖支持、必要复查结束后写 `project_status` 的 `kind=completion`。任务完成、执行退出与项目完成是三件事；论文写作、排版和对外发布未自动启用。

## 材料：12 个

原 19 个材料中的协作脚手架已收进任务系统或实例私有 workspace：

| 现材料 | 作用 |
| --- | --- |
| `tasks` | 任务中心：研究、辅助、事实/定义审核、复查；阶段结果保留完整报告与证据 |
| `facts` | 原生 graph，只存 active/verified 正式事实；`predecessors`、`definitions`、`glossary_refs`、`source_refs` |
| `glossary` | 已接受共享定义；由 verifier 在事实通过后或定义审核通过后写入 |
| `global_memory` | 共享发现、死路、文献调查与宏观审计；不是正式前提 |
| `route_board` | main 的路线组合、证据、障碍和重启条件 |
| `checkpoints` | main 的九节完整复盘快照 |
| `expert_guidance` | 用户指令原话与当前忠实摘要（含指定论文与禁用出处） |
| `computations` | worker 用实际工具得到的有界计算结果、输入与局限 |
| `worker_reports` | 每位 worker 自己的逐轮报告主题；main 据此读取进展 |
| `sources` | 真实出处、版本、片段与书目勘误；纯书目更正不替换事实 |
| `project_status` | main 的项目完成记录，必须引用覆盖目标的已核验事实 |
| `user_messages` | 发给 main 的普通用户消息；不注入其它科研角色 |

删除的协作材料：`assignments`、`goal`、`helper_tasks`、`helper_results`、`recheck_tasks`、`recheck_reports`、`review_feedback`、`local_memory`。`facts` 与 `glossary` 只保留正式/待复核状态，不再有 `proposal` 提案状态。私有草稿改用实例 workspace，目标与阶段由 main 在续接会话、路线板和检查点中内部维护。

## 任务类型

| 类型 | 承办岗位 | 派发 | 创建者 | 说明 |
| --- | --- | --- | --- | --- |
| `research` | worker | assigned | main | 交给常驻研究员的问题与成功标准；完成或阻塞后回到自主循环 |
| `helper` | helper | dedicated | main | 有界辅助探索；结果始终 `unverified` |
| `review_fact` | verifier | dedicated | worker | 事实候选审核；通过后 verifier 写事实和词表 |
| `review_definition` | verifier | dedicated | worker、main | 共享定义审核 |
| `recheck` | verifier | dedicated | main、worker | 正式记录与依赖复查 |

不同 `review_*`/`recheck` 任务各自绑定独立 verifier 实例，可并行审核。`research` 任务默认 P2，审核/复查 P1；main 可调整优先级、恢复或取消未终态任务。具体字段契约见 [agents.yaml](agents.yaml)，字段级权限见 [permission-limits.json](characters/permission-limits.json)。

## 权限和状态映射

| 原项目内容 | 原生配置 | 约束 |
| --- | --- | --- |
| fact_submit / fact graph | `review_fact` 任务 + verifier `state.append(facts)` | worker/helper/main 对 facts 只读；verifier 绑定任务后写正式记录 |
| 项目 glossary / glossary_introduces | `review_definition` 任务 + verifier `state.append(glossary)` | 事实 definitions 通过后登记；同类定义复用，不覆写旧定义 |
| gm_add/search/get | `global_memory` + `state.*` | 共享认知，不是事实 |
| 本人工作笔记 | 实例私有 `workspace.*` 文件 | 其它实例不可读 |
| TASK.md / 方向指导 | `research` 任务输入 | runner 绑定到 worker；不再有 assignments 材料 |
| speculative subagents | `helper` 任务 | 有界新会话，结果 unverified，无事实写权，不嵌套派发 |
| 审查报告 / verify logs | 任务 `domain.stage_results` | summary、critical_errors、gaps 必填，保留完整报告与证据引用 |
| 外部出处与书目更正 | `sources` / `corrects` | 真实版本可追溯；纯书目修正不更换事实 ID |
| 前提撤销与更正 | `recheck` 任务 | 同一独立 verifier 通道检查完整依赖，无自动科学级联 |
| 成果与完成 | `project_status` | 仅 main，引用 active/verified 事实且覆盖全部题面 |

`facts.predecessors` 是完整依赖声明；`graph_links` 在网页从它派生 incoming 显示，state.query 的 relation 只遍历实际 edge。科学影响检查以引用字段及传递闭包为准，不能只信一个 `verified` 标签。

## 工具与边界

全部科研状态使用统一 `state.*`，任务协作用 `task.*`，`deployment.extensions` 为空。没有运行扩展、专用控制器或上游 daemon。

- `tools/scripts/theorem_search.py`：实际请求 Matlas 外部数学检索；状态材料不能自行发 HTTP。未配置或失败明确返回错误，不解释成“没有定理”。
- `tools/scripts/polynomial_probe.py`：用 Python 标准库 `Fraction` 做精确有理多项式展开、点值和有限整数网格检验；只开放给 worker。worker 把问题、参数、结果与局限写入 `computations`，有限检验不证明全域结论。
- verifier 与 helper 不执行计算；verifier 逐条读书面证明，不运行工具验证计算主张。论文正文阅读和下载复用执行端实际开放的原生能力，不额外封装方案工具。

main 通过框架已有 `session.resume` 连续思考；worker、helper、verifier 使用新会话。`OPERATOR.md` 和普通用户消息只提供给 main；verifier 不接收总课题、主控路线或 helper 意见。没有移植上游数据库、CLI、BM25 缓存、进程管理器、验证服务或时钟守护进程；不宣称严格复现 30 分钟/4 小时唤醒时序。代码强制权限、模型准入、任务绑定、阶段结果 schema、证据真实性、状态与引用条件；数学判定、符号覆盖和依赖闭包仍由角色负责。

## 使用与验证

在框架根目录运行：

```bash
python scripts/bootstrap.py
.venv/bin/python -m pip install -e profiles
.venv/bin/python -m cordate init workspace/pharos --template pharos
.venv/bin/python -m cordate validate workspace/pharos
.venv/bin/python -m cordate doctor workspace/pharos
```

核对预设模型，配置执行端认证、`project.yaml` 与 `OPERATOR.md`，再运行。课题采用后的完整方案位于 `agent-profiles/<方案标识>/`，研究状态位于 `research-state/<方案标识>/`；不要把新 schema 直接覆盖旧运行数据库。新建课题继承新模板，旧课题按 [上游行为核对与迁移](../../docs/upstream-profile-fidelity.md) 显式处理。

主控单独配置 1 个常驻实例，思考档位为 `ultra`。7 个常驻 worker 分为两组：`workers` 3 个 `xhigh`，`workers_max` 4 个 `max`。verifier 和 helper 继承共享档位 `max`，helper 并发上限 2，verifier 按审核任务并发。main 与 verifier 在主节点运行，worker 与 helper 可在参与节点运行。

本模板不使用 `goal` 阶段材料或材料触发器。main 在普通续接轮次中执行控制复盘与重大审计，按任务优先级和实际科学结果调整分工；结项直接由 `project_status` 的 completion 记录确认。`pharos-simple` 复用本模板，并增加猜想留言板和六个猜想研究任务类型（见 [pharos-simple README](../pharos-simple/README.md)）。

测试 `tests/test_factgraph_profiles.py`、`test_research_state_repairs.py`、`test_upstream_profile_fidelity.py` 使用真实 Node/Runtime/SQLite/工具权限；科学决策是受控输入，不调用真实模型，也不证明数学模型的实际推理正确性。
