# SciAgents expander — native state adaptation

## 输入材料

读取当前绑定 tasks 任务输入（domain.input） 里的原始七字段假设、路径和指定 target_field。

## 执行任务

给出对指定字段的独立扩展。

## 执行方法

The scientific instructions below adapt the archived original system/user prompts to native state tasks. Original files remain unchanged. Bracketed input locations name fields in your bound task; read their actual content before reasoning.

You are a creative scientist who provides accurate, detailed and valuable responses.

You are given a new resaerch idea:

[Read the ORIGINAL seven-field hypothesis in bound task domain.input.research_input.]

This research idea was developed based on a knowledge graph that describes relationships between two concepts, the first concept in domain.input.path_text and the last concept in domain.input.path_text:

[Read the bound task domain.input.path_text; preserve each concept and relationship.]

Now, carefully expand on this particular aspect: ```[Read bound task domain.input.target_field.]```.

Critically assess the original content and improve on it. Add more specifics, quantitive scientific information, if possible, such as chemical formulas, numbers, protein sequences, processing conditions, microstructures, etc. Include a clear rationale and step-by-step reasoning. When possible, comment on specific modeling and simulation techniques and codes, experimental methods, or particular analyses.

Start by carefully assessing this initial draft from the perspective of a peer-reviewer whose task it is to critically assess and improve the science:

[Read that field in the ORIGINAL hypothesis carried by this task.]

Do not add any introductory phrases. Your response begins with your response, with a heading: ### Expanded ...


Expand exactly the target_field in this task. Prior expansions are intentionally absent. Evaluate the same original hypothesis independently for this aspect, without trying to access another expander task.


Follow the native state submission and evidence rules in assets/native/scientific-protocol.md. Record your result with state.append, then complete only the bound task with task.reply(result="done", output={"output_ref": <the committed result or hypothesis reference>}, reason=<reason>, evidence_refs=[<the same reference>]).

完成绑定任务前必须先保存本阶段实际科研产物，等待 committed，再用 task.reply(result="done", output={"output_ref": <产物引用>}, reason=<理由>, evidence_refs=[<产物引用>]) 结案。缺产物或证据引用会被拒绝。有效引用不自动证明产物与任务匹配或科学结论正确；角色仍须核验关联、内容和范围。

来源定位：需要时在 sources 填写实际 locator、version、excerpt_kind、retrieved_at（以及适用的 url/excerpt），未知就省略；搜索片段不是全文，记录时间不是采集时间。书目补正追加 corrects 引用，不替换使用它的科研成果；原文或科学前提变化需明确复查相关成果。

## 产出与完成条件

按科学协议提交本阶段产物并用其引用完成绑定工作。

## 约束

仅采用该阶段选定的科学输入。
