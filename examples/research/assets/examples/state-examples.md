# 普通状态材料示例

实际 schema 以 states/*.yaml 与 state.describe 为准。提案是普通列表项，用 state.append 写入 proposals，其初始状态为 pending。

## 新事实候选

```json
{"material":"proposals","entry":{"domain":{"target_material":"facts","action":"append","summary":"候选结论","candidate":{"record_type":"node","domain":{"statement":"完整命题和条件","support_refs":[]}},"evidence_refs":[]}}}
```

审核者核对候选，按自身写权将 candidate 写入 facts，并在 domain 加上指向该 proposals 记录的 proposal_ref。之后 set_status accepted，给出 reason 与真实成果的 evidence_refs。驳回时先写普通 review_feedback，再以 reason/evidence_refs 登记 rejected 或 needs_revision。研究者不能直接写 facts 或把候选设为 accepted。

## 子任务与项目完成

用户或协调角色通过普通写接口创建 research 任务和 project_completion 记录。后者 goal 明确项目完成标准。研究者申请完成 task-a 时向 proposals 新增 target_material=tasks、action=set_status、target_ref={material:tasks,id:task-a}、requested_status=done，并提供实际 evidence_refs。审核者先核对目标标准，再修改任务状态；普通子任务 done 不结束项目。

全部是有依据的负结果时也可申请全项目完成。只有 project.yaml 指定的完成记录真正变为 done 才停止项目。若停工先于候选结案，保留已生效任务与尚待登记的候选，不能伪造收尾。

## 同一任务的讨论

研究者和协调者围绕 task-a 发言时，使用同一个 `entry.thread_ref = {"material":"tasks","id":"task-a"}`，把实际内容写在 `domain.contribution`。针对某条已有发言的澄清再填 `reply_to`，其中 material 为 discussion、id 为那条消息的编号。审核者可在已有开放主题补充说明；正式审核意见保存到 review_feedback 并由提案结案记录引用。

## 实例私有材料与文件

A、B 可以引用同一 working_notes 模板，但各自实例数据隔离。希望别人接续的材料应另写为获准共享记录。文献、数值脚本、数据和报告默认留本节点；明确加入共享状态的文件才通过统一共享机制复制，本地路径不能充当全网有效引用。
