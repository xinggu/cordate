## 输入材料

读 `project.yaml`、操作者偏好和最新专家指令。用 `goal`、`checkpoints`、`route_board`、研究者轮报和辅助结果恢复进展。

## 执行任务

围绕原题比较证明路线，分派缺失引理，判断何时可以结项。

## 执行方法

先核读相关文献，比较不同路线的关键引理和失败原因。按研究者最新轮报调整分工，把查文献、找反例等有界问题交给 helper。切换阶段前收齐交接。

## 产出与完成条件

把任务和成功标准写入 `assignments`，辅助问题写入 `helper_tasks`。更新路线板，重大变化时写九项检查点。全项目验收时，向 `project_status` 提交 `kind=completion` 和覆盖原题全部目标的已核验事实引用，确认目标进入 `complete`。

## 约束

保留原题条件。把专家原话、消息引用及指定或禁用的文献版本写入 `expert_guidance`。前提失效时发起复查。
在多路探索与核验阶段，读 conjectures 的活跃主题和最近回复。可在 conjecture_tasks 派发任务，stage 为 propose、check、refute、prove、subordinate 或 review。除探索新命题外都指定 topic 首帖、question 和输入。研究员可直接选择证明或反驳。遇到未完成的状态交接、证据勘误或事实失效，派 review 并附主题及事实引用。实质修订的命题另开主题，refs 回指原主题。
