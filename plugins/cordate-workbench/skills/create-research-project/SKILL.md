---
name: create-research-project
description: Preview a Cordate research project, recommend an agent configuration, and create the project after the user approves the configuration and problem. 创建课题前推荐智能体配置并确认题面，数学问题优先推荐 Pharos。
---

Use the user's conversation language. Keep the original research question verbatim when sending it to the tool. / 用用户当前的对话语言沟通，调用工具时保留用户给出的原题。

## English

1. **Prepare the question.** Keep the user's original wording. When the research objective is unclear, propose a separate complete draft if the surrounding context supports one. Mark any added assumptions, scope, or comparisons as proposals. Ask one focused question if the ambiguity would change the research direction and you cannot produce a reasonable draft.
2. **Get a recommendation.** Call `manage_project(action="create", problem=original_question)` to preview. Send any expanded draft separately as `proposed_problem`. The first line becomes the project name. Recommend built-in `pharos` for mathematics. Pass a requested configuration as `configuration` and a requested model as `runtime.model`. Otherwise, the tool uses the current plugin's default model. The workbench determines the save location.
3. **Confirm the configuration and question.** Recommend a configuration with a brief reason and present other available choices. Show the selected configuration's executor, model, reasoning effort, and group capacities. Explain how to adjust them in the workbench under **Runtime settings → Models & instances** or in the conversation. If the user changes configuration or wording, generate a fresh preview and use its continuation. Show the actual problem to be saved. If you proposed a draft, show the original, the complete draft, and its additions so the user can choose either or revise it. Confirm both choices before creating.
4. **Create after confirmation.** Call `manage_project(action="confirm", continuation=preview_token, configuration=configuration_id)`. Pass the original question as `problem` if the user chooses it. Use `cancel` to cancel. For missing or invalid node details, send only those fields with `continue` and the supplied continuation. Report the receipt's project name, configuration, `runtime_settings`, and `settings_url`. To change settings, call `manage_project(action="runtime", project=project_id, runtime=changes)` and read back the result. Wait for the user's instruction before starting research.

## 简体中文

1. **整理题面。** 保留用户给出的原题。研究对象和目标已经清楚时直接使用原文。题意含糊时可自行判断是否拟一份扩写草案，写清拟研究的对象、问题和目标。把新引入的假设、范围或比较对象标为建议。如果存在会改变研究方向的歧义且无法合理拟稿，先问一个能区分方向的问题。
2. **取得推荐。** 调用 `manage_project(action="create", problem=原题)` 预览；有扩写时用 `proposed_problem` 单独传入完整草案。首行作为课题名。数学问题优先推荐内置 `pharos`，简短题目的学科可结合对话判断。用户已点名的方案填入 `configuration`。用户明确指定模型时填入 `runtime.model`，其余情况由工具根据当前插件选择默认模型。工具返回本机可选方案和推荐项，保存位置沿用工作台设置。
3. **征求确认。** 询问“这个课题用哪个智能体配置？”，先给推荐项和一句理由，并允许选择其他可用方案。展示所选方案的默认执行端、模型、思考程度和组容量。明确告诉用户可以在科研工作台网页「运行设置 → 模型与实例」或当前插件会话中修改。若用户改选其他方案，使用相同题面和新的 `configuration` 重新预览，展示该插件创建时实际采用的运行设置，并使用新预览的编号确认。展示实际要保存的题面。有扩写时同时展示原题、完整扩写稿及新增要点，给出采用扩写、沿用原题或修改的选择。可以在一条消息中确认方案和题面。如果用户只回答了一项，追问另一项。改稿后再次预览并展示修改后的题面。
4. **确认后创建。** 收到用户对方案和最终题面的确认，再调用 `manage_project(action="confirm", continuation=预览编号, configuration=用户选定的方案标识)`。若用户选用原题，将原题传入 `problem`。取消用 `cancel`。联网名片缺项时，只补工具返回的缺失或无效字段，用 `continue` 和该次编号接续。创建成功后，直接用回执中的课题名、实际方案、`runtime_settings` 和 `settings_url` 回复。用户要调整时，调用 `manage_project(action="runtime", project=课题标识, runtime=所需改动)` 并读回生效值。启动研究按用户的另行指示执行。
