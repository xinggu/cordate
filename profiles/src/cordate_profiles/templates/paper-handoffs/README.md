# 数学论文简化 · 工单与交接卡

在科研工作台打开智能体配置库，从「数学论文简化 · 工单与交接卡」保存配置，再用该配置创建课题。模板名称沿用原交接卡示例，运行机制已改为统一任务系统。一个课题处理一篇论文。绑定支持续接同一会话的执行端与实际模型后，打开课题的「列表 → manuscript」（配置编辑器中的显示名称为「论文稿件」），点击「提交记录」，粘贴含参考文献的 Markdown 或 LaTeX 全文，可填写作者要求 `brief`。

## 任务化交接

本模板原先用 `workflow.tasks` + `workflow.watchers` 自动开单和 `on_result.map` 映射交接；现已迁移到统一 `tasks` 任务系统，移除 workflow、watcher 和材料触发器，新增常驻 `coordinator`（论文流程协调员）负责观察稿件并开启/恢复交接。协调员只读稿件元数据与任务记录，不读正文、`brief` 或 `notes`。

| 工作 | 原生配置 |
| --- | --- |
| 新稿进入待办 | 协调员在 active 稿件无未终态任务时用 `task.delegate(rule="simplify_manuscript", input={"manuscript": 稿件引用})` 开单；`blocked`/`author_input` 之后只有稿件被作者更新才重新开单 |
| 按节寻找证明简化、核对出处、改写全文中的本节 | 简化员在绑定 `simplify_manuscript` 任务内跑三步 Flow，`remaining` 非空时用 `state.update` 原地保存工作稿，记录编号不变，不提前结束任务 |
| 整稿独立审核 | 全部小节完成后，简化员原地保存整篇清稿，先调用 `task.delegate(rule="review_manuscript", fields={"input":{"manuscript":稿件引用,"editor_note":"..."}})` 创建独立审核任务，再对当前任务 `task.reply(result="submitted", output={"completion_note":"..."}, evidence_refs=[稿件])`；审核员新开会话，只读清稿 `domain.text` 与 `editor_note`，读不到 `brief`/`notes` |
| 退回与作者决定 | 审核员提交 `revise` 前创建新的 `simplify_manuscript` 任务并把 `finding` 写入其 `review_focus`；`accepted` 直接触发项目完成；`author_input` 结束任务等待作者更新，协调员检测新版本后才开新单 |
| 过期稿件保护 | 两个任务类型都钉住创建时的稿件版本。若稿件在审核/简化期间被其他执行修改，`task.reply` 返回冲突，旧任务不能批准新稿；每张任务及其结果都留在 `tasks` 中可追溯 |

## 材料与角色

最终只有 **2 个材料**：

| 材料 | 作用 |
| --- | --- |
| `tasks` | 共享任务材料：`simplify_manuscript` 与 `review_manuscript` 两种任务类型、阶段结果和版本钉住信息 |
| `manuscript` | 论文正文、作者要求 `brief`、待处理小节 `remaining` 与简化员私有记录 `notes`；状态保留 `draft`/`archived`，无路由字段 |

角色为 `coordinator`、`simplifier`、`reviewer` 三个；`coordinator` 是为替代 workflow watcher 而增加的最小协调角色，不参与科学判断。材料数由 1 变为 2、角色数由 2 变为 3；这是去掉旧 workflow/触发器、统一到任务系统后的取舍。

## 任务契约与交接

- `simplify_manuscript`（simplifier，dedicated；协调员或审核员创建）
  - 输入：`manuscript`（active 稿件引用，**必填且 pin**）、`review_focus`（可选）。
  - 输出：`completion_note`（必填）。
  - 结论：`submitted`（完成当前任务并创建审核任务；要求 reason 与证据）、`blocked`（写明待决事项；要求 reason）。
- `review_manuscript`（reviewer，dedicated；协调员或简化员创建）
  - 输入：`manuscript`（active 清稿引用，**必填且 pin**）、`editor_note`（必填）。
  - 输出：`finding`（必填）。
  - 结论：`accepted`（要求 reason 与证据，触发项目完成）、`revise`（要求 reason；审核员先创建携带 `review_focus` 的新简化任务）、`author_input`（要求 reason；等待作者更新）。
- 项目完成条件：`tasks` 中存在 `domain.kind=review_manuscript`、`domain.outcome=accepted`、`status=completed`、`record_state=active` 的任务，且最后写入角色为 `reviewer`。
- `task.reply` 的 `output` 必须严格匹配结果契约；缺少必填字段、存在未声明字段、引用失效稿件或任务输入钉住版本已变化时都会被拒绝。作者要求 `brief` 与简化员 `notes` 不在审核员读取字段中。

## 与 paper-simplification 的区别

- 本模板用两个独立任务类型显式交接，并在任务输入上钉住稿件版本，重点展示 `tasks` 的任务间 handoff 和过期版本拒绝。
- [paper-simplification](../paper-simplification/README.md) 使用单个 `paper_simplification` 任务的 `simplify ↔ review` 多阶段循环，清稿用 `state.replace` 生成新版本。
- 两者都保留原来的三步改写 Flow、独立审核规则、`searxng_search`/`read_arxiv` 工具和原生状态权限。旧 `workflow` 的通用能力仍由核心测试独立验证，不再依赖本模板。

## 工具与边界

`searxng_search` 从节点配置的 `SEARXNG_URL` 收集候选文献；`read_arxiv` 从 arXiv HTML 读取可定位的原文片段。两者只做框架状态接口无法完成的外部访问，依赖网络及 `tools/requirements.txt` 中的 Python 库。搜索片段只用于发现来源；出处、版本、引文适用性和数学正确性由科研角色核查。

## 使用

在工作台创建配置并提交 `manuscript` 后启动运行，协调员会开启 `simplify_manuscript` 任务。也可直接初始化：

```bash
.venv/bin/cordate init workspace/paper-handoffs --template paper-handoffs
.venv/bin/cordate validate workspace/paper-handoffs
```
