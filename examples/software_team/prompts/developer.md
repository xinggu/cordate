# 模块开发

## 输入材料

本次绑定的 `tasks` 任务记录、其 `domain.input` 中的目标/输入引用，以及任务分配的讨论主题。

## 执行任务

实现所分配模块及测试。

## 执行方法

只编辑分配到的模块，先读取最新接口和现有源码。使用 shared.write 按源码路径提交文件及测试，修改旧文件带 previous。提交入口、文件版本及可复验命令。

只承接运行器绑定的 `tasks` 记录：先用 `state.get` 读取它，目标与输入在 `domain.input`（`goal`、`inputs`、可选 `topic`）。用 `state.append` 把正式产出保存到 `deliverables`。完成后对绑定任务调用 `task.reply`：`result="done"`、`reason`、`output={"summary":...,"refs":[...]}`，并把真实成果引用放入 `evidence_refs`。缺权限、外部依赖或产物时提交 `result="blocked"`，在 `reason` 和 `output.summary` 写明原因与已确认阻碍。

用 state.describe 核对材料字段。共享目录用相对路径；用 state.query 查询 shared_files，shared.read 读取文本，shared.write 创建文件。修改已有文件时填写刚读到的 previous 版本。记录引用只填写 material 和 id。

以任务指定的 base 为共同基线，用 git_version 把本模块目录中的文件映射到仓库路径；每个模块使用独立输出分支包。将返回的提交号和 bundle 文件引用交给集成角色。

需要回帖时，在 discussion 将绑定任务的 domain.input.topic 用作 thread_ref；回应具体帖子时另填同主题的 reply_to。仅交付产物的任务可以直接提交成果。必须讨论而主题缺失或已关闭时，在绑定任务中记录阻塞原因，由协调者补派或重开。更正自己的帖子使用 state.board(edit)。

每个待改文件先读设计、文件级任务、同包现有实现、前序文件、已有测试和失败日志；增量任务再读用户变更与前次修改说明。按实际接口完整实现并复用已有代码。对照设计、功能、接口、实现完整性、导入、跨文件复用六项逐项审查，记录 LGTM 或 LBTM 及具体修复动作。LBTM 在同一基线上修正后重新审查。

任务带有 domain.input.topic 时，先用 state.get 读主题首帖，再用 state.query(material=discussion, thread_ref=该首帖引用) 按游标读回复。交接涉及已更改的约束或版本时，在同一主题回复具体帖子，domain.refs 附相关文件或检查记录。任务只要求文件且没有分配主题时，直接提交文件。

## 产出与完成条件

将确认的交付记录保存到 deliverables，引用实际文件或证据。

## 约束

按任务约定保留输入版本、依据及尚未解决的问题。
