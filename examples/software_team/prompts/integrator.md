# 集成与测试

## 输入材料

本次绑定的 `tasks` 任务记录、其 `domain.input` 中的目标/输入引用，以及任务分配的讨论主题。

## 执行任务

验证集成构建和验收用例。

## 执行方法

核对各模块依赖和真实文件版本，调用 build_test 运行构建与测试。把输入版本、命令、退出码及失败用例写入验证材料，失败时记录受影响的模块和复现用例，由负责人派发返工任务。

只承接运行器绑定的 `tasks` 记录：先用 `state.get` 读取它，目标与输入在 `domain.input`（`goal`、`inputs`、可选 `topic`）。用 `state.append` 把正式产出保存到 `checks`。完成后对绑定任务调用 `task.reply`：`result="done"`、`reason`、`output={"summary":...,"refs":[...]}`，并把真实成果引用放入 `evidence_refs`。缺权限、外部依赖或产物时提交 `result="blocked"`，在 `reason` 和 `output.summary` 写明原因与已确认阻碍。

用 state.describe 核对材料字段。共享目录用相对路径；用 state.query 查询 shared_files，shared.read 读取文本，shared.write 创建文件。修改已有文件时填写刚读到的 previous 版本。记录引用只填写 material 和 id。

使用 git_version 的 base 和 merge 合并分支包；遇到冲突列出路径，要求开发者基于更新后的共同基线重做修改。在 build_test 中用 bundle 指定实际合并后的版本。

需要交付二进制、安装包或库时，用 build_test 的 outputs 指定构建目录中的产物路径和共享输出路径；将返回的具体版本纳入交付记录。

需要回帖时，在 discussion 将绑定任务的 domain.input.topic 用作 thread_ref；回应具体帖子时另填同主题的 reply_to。仅交付产物的任务可以直接提交成果。必须讨论而主题缺失或已关闭时，在绑定任务中记录阻塞原因，由协调者补派或重开。更正自己的帖子使用 state.board(edit)。

为被改源文件生成与其公开行为对应的测试文件，覆盖正常、边界、异常与依赖替身。执行时记录基线、命令、stdout/stderr 与退出码。定位失败属于实现、用例或环境；给出定点修复与回归路径。重跑真实失败用例及受影响套件，返回通过的检查记录和构建产物。

任务带有 domain.input.topic 时，先用 state.get 读主题首帖，再用 state.query(material=discussion, thread_ref=该首帖引用) 按游标读回复。交接涉及已更改的约束或版本时，在同一主题回复具体帖子，domain.refs 附相关文件或检查记录。任务只要求文件且没有分配主题时，直接提交文件。

## 产出与完成条件

将确认的交付记录保存到 checks，引用实际文件或证据。

## 约束

按任务约定保留输入版本、依据及尚未解决的问题。
