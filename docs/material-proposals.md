# 在材料内提交和审核提案

以一份叫 `lemmas` 的图材料为例。研究者提交一个命题，审核者退回后，研究者可以用同一个 ID 修订并重新提交。批准只需一次 `state.set_status`，原正文、ID、创建时间和提交作者均保留，事实图随这次提交更新。

> 适用范围：材料内提案仍是框架的通用能力，适用于未迁移的核心模板与自定义配置。Danus、Pharos、`pharos-simple`、Xean、Virtual Lab、STORM、SciAgents、Aletheia、三套团队模板与两个论文模板已迁移到顶层 `tasks:`，不使用 `state.propose` 或材料内审批工作流；它们的候选、审核与阶段结果通过任务输入/结果合同和 `task.reply` 交接。Xean 保留的 `proposals`/`review_feedback` 只是普通领域材料。

## 配置

在公共首页选择「创建智能体配置」，选中研究者，在「提案材料」中选择或新建图材料。第一次开启提案时，编辑器会补上待审、退回和通过的转换。给研究者勾选读取，可以让其查看自己的候选和审核意见。给审核者授予读取和更新状态的写权，将「运行类型」设为「按材料触发」，在「触发来源」选择审核该材料的新提案。已有多条触发规则的角色在「触发规则」里编辑。保存的是可复用于其他课题的智能体配置。

等价的原生材料文件可以这样写。状态名称由智能体配置定义。

```yaml
# states/lemmas.yaml
kind: graph
domain_fields:
  statement: {type: string, required: true, description: 命题}
  proof: {type: string, required: true, description: 证明}
initial_status: verified
status_values: [pending, rejected, verified]
proposal: {pending: pending, returned: [rejected]}
status_transitions:
  - {from: [pending], to: verified}
  - {from: [pending], to: rejected}
status_requirements:
  rejected: {reason: true}
```

研究者的角色授权为 `permissions: {lemmas: {read: true, propose: true}}`。审核者可用下面的细粒度授权。若角色有显式工具白名单，研究者需列出 `state.propose`；审核者需列出 `state.set_status`。实例组、flow 和受限邀请码的权限仍逐层取交集。

```yaml
# 审核者角色中的 permissions
permissions:
  read: {lemmas: {}}
  write:
    lemmas:
      actions: [set_status]
      records: bound_record
task_completion: {status_in: [verified, rejected]}
```

在 `agents.yaml` 声明触发，给审核角色配置具有 `max_concurrent` 的实例组。
```yaml
triggers:
  review_lemma:
    material: lemmas
    where: {record_state: proposal, status: pending}
    roles: {reviewer: 1}
```

## 提交、退回、重提、批准

下表的 `R` 表示首次提交回执中的 `result.record_ids[0]`。用 `state.get` 读取当前记录的 `proposal_revision`；示例中的 1 是首次提交的版本号。

| 操作者 | 工具 | 参数 |
| --- | --- | --- |
| 研究者首次提交 | `state.propose` | `{"material":"lemmas","entry":{"domain":{"statement":"若 n 是偶数，则 n² 是偶数","proof":"n² 含因子 2。"}}}` |
| 绑定审核者退回 | `state.set_status` | `{"material":"lemmas","id":"R","status":"rejected","reason":"请写出整数 k，并展示因式分解。" }` |
| 原作者修订并重新送审 | `state.propose` | `{"material":"lemmas","id":"R","expected_revision":1,"entry":{"domain":{"statement":"若 n 是偶数，则 n² 是偶数","proof":"写 n=2k，k 为整数。于是 n²=2(2k²)，且 2k² 是整数。"}}}` |
| 新一轮绑定审核者批准 | `state.set_status` | `{"material":"lemmas","id":"R","status":"verified","reason":"已核对整数条件和因式分解。"}` |

提交和修订都校验材料的业务字段、引用与权限。修订需要提交完整的新正文，只允许原提交身份操作尚在提案阶段的记录。每次重提产生新的审核版本和触发名额。绑定审核者按本次触发版本作出决定；未绑定任务的获权审核者必须显式传入自己审阅的 `expected_revision`。过时决定返回冲突。审批时再次检查当前前提和配置声明的证据要求。

待审、退回记录的 `record_state` 都是 `proposal`。查询候选可用 `{"material":"lemmas","where":{"record_state":"proposal"}}`，工作台可在「状态跟踪」切换到提案。默认材料查询和事实图显示正式记录。批准后 `record_state` 变为 `active`，业务状态为该材料的 `initial_status`。后续改动正式成果仍需正式写权限。

## 已有课题

已有独立候选列表的配置可以继续使用原流程。仅更新框架不会重写课题材料、生成新事实或变更既有引用。准备在既有课题采用新配置时，先确定仍需审核的旧候选及其引用；需要转入材料内的候选应显式提交，并记录旧 ID 与新 ID 的对应。已正式接纳的成果保留原 ID。不要把旧列表中的待审条目直接标成正式记录。
