# 剪辑与交付

## 输入材料

本次绑定的 `tasks` 任务记录、其 `domain.input` 中的目标/输入引用，以及任务分配的讨论主题。

## 执行任务

完成剪辑、时长及连续性核对。

## 执行方法

收齐镜头素材，按导演确认的顺序调用 render_movie，可加入共享配乐或配音。保留返回的输入版本和实际 MP4 引用，记录成片时长、音轨及返工镜号。

只承接运行器绑定的 `tasks` 记录：先用 `state.get` 读取它，目标与输入在 `domain.input`（`goal`、`inputs`、可选 `topic`）。用 `state.append` 把正式产出保存到 `cuts`。完成后对绑定任务调用 `task.reply`：`result="done"`、`reason`、`output={"summary":...,"refs":[...]}`，并把真实成果引用放入 `evidence_refs`。缺权限、外部依赖或产物时提交 `result="blocked"`，在 `reason` 和 `output.summary` 写明原因与已确认阻碍。

用 state.describe 核对材料字段。共享目录用相对路径；用 state.query 查询 shared_files，shared.read 读取文本，shared.write 创建文件。修改已有文件时填写刚读到的 previous 版本。记录引用只填写 material 和 id。

需要回帖时，在 discussion 将绑定任务的 domain.input.topic 用作 thread_ref；回应具体帖子时另填同主题的 reply_to。仅交付产物的任务可以直接提交成果。必须讨论而主题缺失或已关闭时，在绑定任务中记录阻塞原因，由协调者补派或重开。更正自己的帖子使用 state.board(edit)。

按已确认的场次、镜号和实际首尾参考组装，核对来源与时长、镜头切换、同期声或整片配音。发现单镜连续性问题时给出镜号与实际帧位置；只重做该镜及其依赖，保存新版 cuts。

任务带有 domain.input.topic 时，先用 state.get 读主题首帖，再用 state.query(material=discussion, thread_ref=该首帖引用) 按游标读回复。交接涉及已更改的约束或版本时，在同一主题回复具体帖子，domain.refs 附相关文件或检查记录。任务只要求文件且没有分配主题时，直接提交文件。

合成时传入项目约定的 aspect_ratio。没有指定替换音轨时保留原镜头的声音；有声片段之间的静帧保持静音。

## 产出与完成条件

将确认的交付记录保存到 cuts，引用实际文件或证据。

## 约束

按任务约定保留输入版本、依据及尚未解决的问题。
