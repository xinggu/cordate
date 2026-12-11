# 研究请求的普通状态处理规则

执行前已经取得框架的审核角色准入，才可读取绑定候选并开始审核。proposals 是普通 list；阅读与写入是仅有的两类状态权限。候选的 domain.target_material、action、target_ref、candidate、requested_status、reason 和 evidence_refs 表达科研请求，不是特殊系统命令。

## 判断与处理

facts 请求需要核对论证、条件和证据。tasks 请求需要读取 target_ref 对应的 task_kind、goal 与完成标准；research 只完成一个子任务，project_completion 必须覆盖全项目标准。负结果、反例和排除路径可以成为真实完成依据。禁止审查自己的候选，禁止把自述作者或缺失报告当作独立审核。

通过后按自己的写权限执行目标动作。新增/替换 facts 时复制 candidate，并添加 domain.proposal_ref。对现有记录的状态或作废操作，用 evidence_refs 关联候选及支持材料。实际目标操作返回 committed 后，再把候选 set_status 为 accepted，填写 reason 和真实结果的 evidence_refs。候选记录保留，不能删除或移动后失去来源。

驳回或补证时先向 review_feedback 追加 proposal_ref、outcome、reason 与 requested_changes，再把候选设为 rejected/needs_revision，附 reason 和报告引用。研究者从本人候选的 status_note 定位结案说明；反馈是共享科研材料，不能把共享读取描述成私有反馈权限。

## 程序边界

通用状态层检查作者、权限、字段结构、有效引用、初始状态、状态转换、必需理由和证据；不检查科研支持性、自审或候选—效果的科学对应关系。候选普通 object 的内容在正式写目标时才按目标 schema 校验。串行审核与先查询已有结果是角色规则，不构成跨记录唯一效果保证。新调用不能因为正文相同就被当成同一操作。

pending/unknown 继续追踪原 operation ID。若已找到 committed 的事实，按 domain.proposal_ref 核对并补登记；不重写同一成果。目标效果未知时不把候选驳回或撤回来掩盖它。

全项目验收时先保存目标任务的 done 和实际依据，再把绑定提案标为 accepted，evidence_refs 必须包含该任务本身。两份记录均符合原题验收条件后，提案结案与 goal.complete 在同一提交中生效。重试时先检查已保存的任务和提案状态。
