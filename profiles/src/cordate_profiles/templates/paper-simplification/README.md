# 数学论文简化

在科研工作台打开智能体配置库，从「数学论文简化 · 逐节改写与独立审核」保存配置，再用该配置创建课题。一个课题处理一篇论文。绑定支持续接同一会话的执行端与实际模型后，打开课题的「列表 → manuscript」（配置编辑器中的显示名称为「论文稿件」），点击「提交记录」，粘贴含参考文献的 Markdown 或 LaTeX 全文，可填写作者要求 `brief`。

## 任务化流程

本模板已改用共享 `tasks` 任务系统：原 `edit_section`、`revise_paper`、`review_paper` 三条材料触发器全部移除，增加一个常驻 `coordinator`（论文流程协调员）负责在没有触发器/watcher 的情况下开启任务。协调员只读稿件元数据与任务状态，不读论文正文、作者要求或简化员私有记录，也不改写稿件。

| 工作 | 原生配置 |
| --- | --- |
| 新稿进入待办 | `coordinator` 发现当前 active 稿件尚无未终态 `paper_simplification` 任务时，用 `task.delegate` 创建任务；作者更新导致旧任务 `blocked`/`author_input` 后，也由协调员检测新版本再开单 |
| 按节寻找证明简化、核对出处、改写全文中的本节 | `simplifier` 在绑定任务内运行三步 Flow（`simplify_proof → check_sources → rewrite_section`，后两步续接本节会话）；`remaining` 非空时用 `state.update` 原地保存工作稿，不提交任务结论，下一轮 Flow 继续下一节 |
| 整稿清稿与送审 | 全部小节完成并通读核对后，简化员用 `state.replace` 生成一份新的 active 清稿记录（旧工作稿留作历史），再 `task.reply(result="submitted", output={"manuscript": 清稿引用, "completion_note": "..."}, evidence_refs=[清稿])`；同一任务的阶段自动从 `simplify` 进入 `review` |
| 整稿独立审核 | 独立审核员冷启动，只读任务阶段结果指定的清稿正文（`domain.text`）与独立取得的文献，不能读 `brief`/`notes`；`task.reply` 的 `output` 必须同时给出 `manuscript` 与 `finding` |
| 退修与作者决定 | 审核 `revise` 让同一任务回到 `simplify` 阶段，简化员从上一阶段结果读取 `finding` 返修；`author_input` 结束任务并等待作者更新稿件，协调员检测到新版本后再开新任务；`accepted` 触发项目完成 |
| 保留历史与最终交付 | 每个工作稿/清稿和任务阶段结果都保留；清稿替换旧工作稿后旧记录作废且有版本链可查 |

## 材料与角色

最终只有 **2 个材料**：

| 材料 | 作用 |
| --- | --- |
| `tasks` | 编译生成的共享任务材料，包含阶段、结果、证据和 `stage_results` 历史 |
| `manuscript` | 论文正文、作者要求 `brief`、待处理小节 `remaining` 与简化员私有记录 `notes`；状态只保留 `draft`/`archived`，不再承载路由字段 `stage` |

角色为 `coordinator`、`simplifier`、`reviewer` 三个。`coordinator` 是为替代触发器/watcher 而增加的最小调度角色；它只有稿件元数据只读（`id/record_state/status/created_at/updated_at`）与 `tasks` 协调权限。

唯一任务类型 `paper_simplification`：

- 输入：`manuscript`（active 稿件引用，必填）、`review_focus`（可选初始返修重点）。
- 阶段 `simplify`：承办 `simplifier`（dedicated）；结果必填 `manuscript`（active 稿件引用）与 `completion_note`；`submitted` 进入 `review`（要求 reason 与证据），`blocked` 结束任务（要求 reason）。
- 阶段 `review`：承办 `reviewer`（dedicated）；结果必填 `manuscript`（所审清稿引用）与 `finding`；`accepted` 完成（要求 reason 与证据，且只有 reviewer 能触发项目完成），`revise` 回到 `simplify`（要求 reason），`author_input` 结束任务（要求 reason）。
- 项目完成条件：`tasks` 中存在 `domain.kind=paper_simplification`、`domain.outcome=accepted`、`status=completed`、`record_state=active` 的记录，且最后写入角色为 `reviewer`。

`task.reply` 的 `output` 必须严格匹配对应阶段的结果字段；缺少 `manuscript`/`completion_note`/`finding` 或引用已作废稿件会被拒绝。审核员的稿件读取权限被限制到 `domain.text`，不会看到 `brief` 与 `notes`。

## 工具与边界

`searxng_search` 从节点配置的 `SEARXNG_URL` 收集候选文献；`read_arxiv` 从 arXiv HTML 读取可定位的原文片段。两者只做框架状态接口无法完成的外部访问，依赖网络及 `tools/requirements.txt` 中的 Python 库。搜索片段只用于发现候选来源；出处、版本、引文适用性和数学正确性由科研角色核查，结论须写明依据。

## 与 paper-handoffs 的区别

- 本模板用一个任务的 `simplify → review` 多阶段循环表达逐节改写和退修，清稿以 `state.replace` 产生新版本。
- [paper-handoffs](../paper-handoffs/README.md) 使用两个独立任务类型 `simplify_manuscript` / `review_manuscript` 交接，稿件原地更新，审核任务输入钉住稿件版本以程序拒绝过期接受。
- 两者都保留同一套三步改写方法、独立审核规则和原生状态隔离；原 `test_workflow_config` 仍独立验证通用 workflow 工单能力，不依赖本模板。

## 使用

在工作台创建配置并提交 `manuscript` 后，启动运行即可由协调者开启任务。也可直接初始化：

```bash
.venv/bin/cordate init workspace/paper-simplification --template paper-simplification
.venv/bin/cordate validate workspace/paper-simplification
```

本版保留三步分节方法、`searxng_search`/`read_arxiv` 能力、作者要求与简化员私有记录隔离、独立审核、退修历史和最终交付；由于移除触发器/watcher，新增最小 `coordinator` 与 `tasks` 材料，材料数由 1 变为 2、角色数由 2 变为 3，这是统一任务模型后的必要取舍。
