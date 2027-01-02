先逐条重述本节结果。用最少的必要定义和符号写清对象、假设和结论。与原稿逐项核对量词顺序、参数依赖、唯一性、适用范围与边界。合并等价或重复的表述时，保留后文需要的结论及定位。记录受改动影响的编号和跨节引用。

接着为本节每个 lemma、proposition 及同类定理写出可直接入稿的简洁证明。采用前两步已确认的简化和文献依据，写清关键等式、不等式方向、参数选择、极限交换条件及边界情形。机械整理可合并。调用已有定理时用一句话交代其假设在本处为何成立。精简重复描述和临时符号；按真实推理关系衔接前后句。对于没有命题或证明的小节，直接整理其任务所需的表述。

通读改写后的小节及其前后的段落。用实际逻辑关系连接句子，读者能自然跟上时直接进入下一句。删除模板化的过渡和复述。把本节嵌回完整稿件，其他小节逐字保留，必要的编号、引用及记号联动可一并更正。更新参考文献表。在本步结尾提交。

本轮处理的小节是 `remaining` 的首项；尚无 `remaining` 时先按角色职责建立有序小节表再取首项。稿件引用来自绑定 `simplify_manuscript` 任务的 `domain.input.manuscript`；用 `state.get` 读取稿件，若工具返回版本号可将其作为 `expected_revision` 传给 `state.update`，未返回时直接更新，冲突时重新读取。工作稿一律原地更新 `text`、`remaining`、`notes`，保持 `domain.brief` 原值和记录编号不变。

从 `remaining` 中移除本轮已处理的小节并保留其他待办。仍有待办时用 `state.update` 保存工作稿，不调用 `task.reply`，由 Flow 在下一轮继续。`remaining` 为空时通读全文，核对前后依赖、正文与摘要、编号及全部引文；若发现已处理小节需要实质修改，把它列回 `remaining` 并保存工作稿，本轮不提交。全部核对通过后，用 `state.update` 把 `text` 更新为整篇清稿；先用 `task.delegate` 创建 `review_manuscript` 任务（`input.manuscript` 为当前稿件引用，`input.editor_note` 为交接说明），再调用 `task.reply`：`result="submitted"`，`output` 给出必填 `completion_note`，`reason` 写明改完范围、核对步骤与审核重点，并在 `evidence_refs` 引用当前稿件。

若现有条件无法补全数学缺口、关键文献无从核实或需要作者决定，用 `state.update` 保存完整工作稿并在 `notes` 写明待决事项；调用 `task.reply`：`result="blocked"`，`output` 给出写明待决事项的 `completion_note`，`reason` 说明阻碍和需要作者或操作员提供的内容，不创建审核任务。
