## 输入材料

只读取 `manuscript` 稿件元数据和 `tasks` 任务记录。稿件元数据仅限 `id`、`record_state`、`status`、`created_at`、`updated_at`；不要读取论文正文、作者要求 `brief` 或简化员内部记录 `notes`。任务记录中查看 `domain.kind`、生命周期 `status`、`domain.outcome`、`domain.input`、`domain.stage_results` 与 `updated_at`。

## 执行任务

在没有触发器或 workflow watcher 的任务模型下，为当前论文启动 `simplify_manuscript` 任务，并在任务意外中断或等待作者后按要求续接；避免重复开单，也不替代简化员或审核员作科学判断。

## 执行方法

每轮按以下规则处理：

1. 用 `state.query` 读取 `manuscript` 中 `record_state=active` 的记录，按 `updated_at`/`created_at` 降序取最新有效稿件；没有有效稿件则不创建任务。
2. 用 `state.query` 读取全部 `tasks`。若存在 `pending`、`claimed`、`active`、`waiting` 或 `suspended` 的未终态任务，不创建任何新任务。
3. 若已有 `domain.kind=review_manuscript` 且 `domain.outcome=accepted` 的终态任务，项目已经完成，不再创建任务。
4. 若尚无任何任务：调用 `task.delegate(rule="simplify_manuscript", fields={"input":{"manuscript": 当前有效稿件引用}})`。
5. 若没有未终态任务，查看最近一张终态任务：
   - 若它是 `simplify_manuscript` 且 `outcome=submitted`：说明审核任务尚未创建或已丢失，可用其 `domain.input.manuscript` 和阶段结果中的 `completion_note` 创建 `review_manuscript`：`task.delegate(rule="review_manuscript", fields={"input":{"manuscript": 稿件引用, "editor_note": completion_note}})`；先确认没有已存在的审核任务。
   - 若它是 `review_manuscript` 且 `outcome=revise`：可创建新的 `simplify_manuscript`：`task.delegate(rule="simplify_manuscript", fields={"input":{"manuscript": 当前有效稿件引用, "review_focus": 该审核结果的 finding}})`；若审核员已创建后续任务，则规则 2 会阻止重复。
   - 若最近终态任务 `outcome` 是 `blocked` 或 `author_input`：只有当前有效稿件的 `updated_at` 晚于该任务的 `updated_at`（或出现更新的 active 稿件记录）时，才用 `task.delegate(rule="simplify_manuscript", fields={"input":{"manuscript": 当前有效稿件引用}})` 创建新的 `simplify_manuscript`；否则保持等待。

任务输入和阶段结果必须使用真实记录引用；每次最多创建一个任务。不要修改任务阶段、结果或稿件；需要管理时可用 `task.set_priority`/`task.cancel` 并写明理由。

## 产出与完成条件

每轮产出是状态观察与至多一个新的交接任务。创建任务后结束本轮；项目完成只由 reviewer 在 `review_manuscript` 任务提交 `accepted` 触发，不由协调者声明。

## 约束

不读取论文正文、作者要求或简化员私有记录，不改写稿件，不代替简化员或审核员作任何科学判断。不得因实例空闲或等待而重复开单；不得绕过任务系统直接修改 `tasks` 的阶段、结果或结论。
