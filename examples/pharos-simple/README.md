# pharos-simple

`pharos-simple` 复用 [Pharos](../pharos/README.md) 的原生任务协作、事实审核和科研流程，并增加猜想留言板与六个猜想研究岗位。所有运行提示词按「输入材料、执行任务、执行方法、产出与完成条件、约束」五段组织；共同协议在 [原生状态协议](assets/adapter/native-state.md)。

## 材料：13 个

`tasks`、`conjectures`、`facts`、`glossary`、`global_memory`、`route_board`、`checkpoints`、`expert_guidance`、`computations`、`worker_reports`、`sources`、`project_status`、`user_messages`。

相对 Pharos 仅多一个领域材料 `conjectures`（猜想留言板）。移除了 `goal`、`assignments`、`conjecture_tasks`、`helper_tasks`、`helper_results`、`local_memory`、`recheck_tasks`、`recheck_reports`、`review_feedback`；旧猜想任务列表并入 `tasks`，其任务类型如下：

| 任务类型 | 承办角色 | 派发 | 创建者 | 主要结果 |
| --- | --- | --- | --- | --- |
| `research` | worker | assigned | main | 研究问题与进展 |
| `helper` | helper | dedicated | main | `unverified` 辅助报告 |
| `review_fact` | verifier | dedicated | worker、conjecture_prover、conjecture_refuter | 报告；通过后 verifier 写事实与词表 |
| `review_definition` | verifier | dedicated | worker、main | 定义审核报告；通过后 verifier 写词表 |
| `recheck` | verifier | dedicated | main、worker | 复查处置与依赖报告 |
| `conjecture_propose` | numeric_explorer | dedicated | main、independent_researcher | 新猜想主题与计算 |
| `conjecture_check` | numeric_checker | dedicated | main、independent_researcher | 独立样本、回复与计算 |
| `conjecture_refute` | conjecture_refuter | dedicated | main、independent_researcher | 主题回复；严格反例另建 `review_fact` |
| `conjecture_prove` | conjecture_prover | dedicated | main、independent_researcher | 主题回复；完整证明另建 `review_fact` |
| `conjecture_subordinate` | subordinate_researcher | dedicated | main、independent_researcher | 子问题引理/计算回复 |
| `conjecture_review` | verifier | dedicated | main、independent_researcher | 裁决复核、重开/更正与报告 |

## 十个角色

| 角色 | 输入和交付 |
| --- | --- |
| `main` | 从固定题面、专家指导、路线板、检查点、猜想主题、轮报与任务结果恢复；用 `task.delegate` 派发研究、辅助和猜想任务，维护路线与九节检查点，最终提交 `project_status`。 |
| `worker` | 按绑定 `research` 任务攻坚；每轮写自己的 `worker_reports`，把完整结论经 `review_fact` 提交给独立 verifier。 |
| `verifier` | 只读绑定任务、正式事实、词表、出处、专家禁用指导和猜想主题；审核事实/定义/复查/猜想裁决，实际写入或处置后再 `task.reply`。 |
| `helper` | 完成有界辅助问题，可在任务指定猜想主题补充背景或障碍，报告始终 `unverified`。 |
| `numeric_explorer` | 用精确多项式工具取样，在猜想留言板开题或回帖，并把真实输入、输出、范围和局限写入 `computations`。 |
| `numeric_checker` | 更换样本、边界或精度独立检查指定猜想，在主题回帖并保存计算。 |
| `conjecture_refuter` | 核对全部假设，构造严格反例；达到标准时创建带 `verdict=已否定` 的 `review_fact` 任务。 |
| `conjecture_prover` | 给出覆盖原命题的书面证明；达到标准时创建带 `verdict=已证明` 的 `review_fact` 任务。 |
| `independent_researcher` | 常驻自主选题、实证与路线探索，可创建各 conjecture 任务并维护主题；不自审、不直接写事实。 |
| `subordinate_researcher` | 承接绑定的引理、计算或案例子问题，在指定主题交回结果。 |

## 猜想留言板与裁决

在课题的「留言板」选择「猜想留言板」。每个首帖写一个命题及全部条件，初始为「活跃」；回复用 `thread_ref` 指向首帖。修改命题条件或结论时新开主题，用 `domain.refs` 引用原主题，保留旧命题与证据。

| 科研信息 | 原生材料及规则 |
| --- | --- |
| 命题与讨论 | `conjectures`（留言板）。作者、时间和主题由框架记录；回复必须引用首帖。 |
| 研究委派 | `tasks` 中的六个 `conjecture_*` 类型；任务输入给 `question`、需要时的 `topic` 与 `inputs`，时间线保留结果。 |
| 数值证据 | `computations` 保存实际输入、工具输出、取样范围和局限；回复用 `refs` 引用。 |
| 核验与裁决 | `facts` 中的证明/反驳可带 `domain.conjecture` 指向首帖、`domain.verdict` 为 `已证明`/`已否定`；只有 verifier 能写事实并把首帖状态改为对应裁决。 |
| 复核 | `conjecture_review` 任务让 verifier 复核首帖、回复与实际事实；原判依据失效时可回帖后把首帖恢复为「活跃」。 |

「已证明」「已否定」都要求理由、本主题的核验回复，以及引用同一首帖且裁决方向一致的 active/verified 事实。有限样本只支持所检范围；论证是否充分、反例是否满足全部假设由独立 verifier 判断。框架强制角色权限、任务绑定、结果字段、引用条件与状态证据。

## 流程与完成

main 在续接会话、`route_board` 与九节 `checkpoints` 中维护固定目标与阶段判断，不再有 `goal` 材料或材料触发器。发现、死路与文献调查在 `global_memory`；专家原话与摘要、禁用出处版本在 `expert_guidance` 并随任务传递。每轮 worker 只读自己的 `worker_reports`，helper 可读路线板和全部轮报，verifier 不读任何共享探索记忆或计算结果。

只有 main 能写 `project_status` 的 `kind=completion`，且须引用覆盖全部题面目标的 current active/verified 事实并确认必要复查已结束。任务完成与执行退出不等于项目完成；论文写作和对外发布不在自动流程内。

## 部署与工具

main 1 个常驻实例使用 `ultra`；7 个常驻 worker 分 3 个 `xhigh` 与 4 个 `max`；verifier、helper 继承共享档位 `max`。`independent_researcher` 常驻 1 个；五个数值/猜想岗位按 `max_concurrent: 1` 各承接一个任务，helper 并发上限 2，verifier 按审核任务并发。默认 Codex App Server、`gpt-6.2-astra`，沿用 Pharos 的模型政策。

`custom.polynomial_probe` 只提供精确有理多项式展开、点值和有限整数网格，不是任意 CAS；verifier、helper、conjecture_prover 不执行计算。`search_arxiv_theorems` 是可选 Matlas 检索；论文下载与正文阅读使用执行端实际原生能力，缺失时如实记录 source gap。

## 使用

在工作台「创建项目」的内置配置中选 `pharos-simple`，或从 Cordate 根目录运行：

```bash
.venv/bin/cordate init workspace/pharos-simple --template pharos-simple
.venv/bin/cordate validate workspace/pharos-simple
```

在课题的 `project.yaml` 填写原题、给定条件和完成标准。运行提示词位于 [prompts](prompts)，必读协议和方法说明位于 [assets/adapter](assets/adapter)。上游契约、技能、原提示词和许可的来源及哈希见 [manifest.json](assets/upstream/manifest.json)。
