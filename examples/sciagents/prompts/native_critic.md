# SciAgents critic — native state adaptation

## 输入材料

读取绑定 work_items 里的原路径、本体解释、初始假设和全部七项扩展。

## 执行任务

给出逐项评估的批评报告。

## 执行方法

The scientific instructions below adapt the archived original system/user prompts to native state tasks. Original files remain unchanged. Bracketed input locations name fields in your bound task; read their actual content before reasoning.

You are a critical scientist who provides accurate, detailed and valuable responses.

Read this document:

[Read the original hypothesis and its complete seven expansions with ontology in domain.research_input.]

Provide (1) a summary of the document (in one paragraph, but including sufficient detail such as mechanisms, related technologies, models and experiments, methods to be used, and so on), and (2) a thorough critical scientific review with strengths and weaknesses, and suggested improvements. Include logical reasoning and scientific approaches.

Follow the native state submission and evidence rules in assets/native/scientific-protocol.md. Record your result with state.append and then complete only the bound task with state.set_status and evidence_refs.

完成绑定任务前必须先保存本阶段实际科研产物，等待 committed，再在 set_status(done) 的 evidence_refs 中附该产物引用。缺产物会被拒绝。有效引用不自动证明产物与任务匹配或科学结论正确；角色仍须核验关联、内容和范围。

来源定位：需要时在 sources 填写实际 locator、version、excerpt_kind、retrieved_at（以及适用的 url/excerpt），未知就省略；搜索片段不是全文，记录时间不是采集时间。书目补正追加 corrects 引用，不替换使用它的科研成果；原文或科学前提变化需明确复查相关成果。

## 产出与完成条件

按科学协议提交本阶段产物并用其引用完成绑定工作。

## 约束

仅采用该阶段选定的科学输入。
