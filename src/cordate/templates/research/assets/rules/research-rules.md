# 研究操作规则

状态字段与允许动作以 state.describe 返回的有效定义为准；本文件不维护第二套 schema。

1. 区分事实、猜想、数值迹象、负结果和无效路径，保留适用条件及来源。
2. 共享正文优先追加，更正沿获准作废/替换路径；未经审核不标为正式事实。
3. 选材步骤具有显式只读权限。深入研究只读取选中状态，基础规范和必装规则仍生效。
4. facts 变更和 tasks 完成都通过 state.append 向普通 proposals 列表提交；用 domain.target_material/action/target_ref/candidate/requested_status 表达目标与内容，附完整依据，保存候选不等于目标已改变。
5. 启动时已有 project_completion 判断任务。普通任务结束或项目标准可核对时应提出完成审核，不要求先产生新事实；负结果也须满足目标标准。
6. 本人 pending 请求先等待；修订用新提案及 resubmits，已有或未知效果先核实，避免每轮重复提出同一完成请求。
7. 私有 working_notes 临时保存本实例工作，跨实例接续材料写入获准共享集合。
8. 同步、认领、重试和成员资格由底层处理；pending 或 unknown 如实表示不确定。
