'use strict';

(() => {
  const names = {
    "aletheia": {
      "candidates": ["待核查的候选证明", "Candidate Proofs for Review"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "problems": ["研究题面与尝试上限", "Research Problems and Attempt Limits"],
      "reviews": ["独立数学核查", "Independent Mathematical Reviews"],
      "solutions": ["验证通过的解答", "Verified Solutions"],
      "unresolved": ["尝试耗尽仍未解决", "Unresolved Problems at Attempt Limit"],
      "work": ["生成或修订任务", "Drafting and Revision Tasks"],
    },
    "blank": {
      "notes": ["研究笔记", "Research Notes"],
    },
    "danus": {
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "user_messages": ["用户消息", "User Messages"],
    },
    "film_crew": {
      "assets_log": ["剧本与镜头", "Scripts and Shots"],
      "cuts": ["剪辑版本", "Edit Versions"],
      "delivery": ["项目验收", "Project Acceptance"],
      "discussion": ["团队讨论", "Team Discussion"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "plans": ["文字规划交付", "Written Planning Deliverables"],
      "shared_files": ["共享文件夹", "Shared Folder"],
      "tasks": ["分工与交接", "Assignments and Handoffs"],
      "user_messages": ["用户消息", "User Messages"],
    },
    "paper-simplification": {
      "manuscript": ["论文稿件", "Manuscript Drafts"],
    },
    "paper-handoffs": {
      "manuscript": ["论文稿件", "Manuscript Drafts"],
    },
    "pharos": {
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "user_messages": ["用户消息", "User Messages"],
      "worker_reports": ["研究者逐轮报告", "Researcher Reports by Round"],
    },
    "pharos-simple": {
      "conjecture_tasks": ["猜想研究任务", "Conjecture Research Tasks"],
      "conjectures": ["猜想留言板", "Conjecture Discussion Board"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "user_messages": ["用户消息", "User Messages"],
      "worker_reports": ["研究者逐轮报告", "Researcher Reports by Round"],
    },
    "public_opinion": {
      "delivery": ["项目验收", "Project Acceptance"],
      "discussion": ["舆情调查论坛", "Public Opinion Forum"],
      "engine_reports": ["分渠道调查报告", "Investigation Reports by Channel"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "reports": ["舆情报告", "Public Opinion Reports"],
      "shared_files": ["共享文件夹", "Shared Folder"],
      "sources": ["信息来源", "Information Sources"],
      "tasks": ["分工与交接", "Assignments and Handoffs"],
      "user_messages": ["用户消息", "User Messages"],
    },
    "research": {
      "conjectures": ["猜想图", "Conjecture Graph"],
      "discussion": ["研究讨论板", "Research Discussion Board"],
      "facts": ["事实图", "Fact Graph"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "proposals": ["研究与完成提案", "Research and Completion Proposals"],
      "review_feedback": ["审核反馈", "Review Feedback"],
      "tasks": ["研究任务列表", "Research Tasks"],
      "user_messages": ["用户消息", "User Messages"],
      "working_notes": ["实例工作笔记模板", "Instance Notes Template"],
    },
    "review-and-finalize": {
      "final_draft": ["定稿", "Final Drafts"],
      "draft_under_review": ["待复核稿", "Drafts for Review"],
    },
    "sciagents": {
      "campaign": ["科学流程完成信号", "Scientific Workflow Completion"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "hypotheses": ["七字段原始研究假说", "Original Seven-Field Research Hypotheses"],
      "knowledge_graph": ["原生研究知识图谱", "Research Knowledge Graph"],
      "paths": ["选中的研究路径", "Selected Research Paths"],
      "research_reports": ["待验证研究报告", "Research Reports for Verification"],
      "results": ["科学阶段的追加结果", "Additional Results by Scientific Stage"],
      "sources": ["图谱来源", "Knowledge Graph Sources"],
      "user_messages": ["用户消息", "User Messages"],
      "work_items": ["绑定到一次科研阶段的任务", "Stage-Specific Research Tasks"],
    },
    "software_team": {
      "answers": ["直接答复", "Direct Answers"],
      "checks": ["构建与测试", "Builds and Tests"],
      "deliverables": ["工程产物", "Engineering Artifacts"],
      "delivery": ["项目验收", "Project Acceptance"],
      "discussion": ["团队讨论", "Team Discussion"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "shared_files": ["共享文件夹", "Shared Folder"],
      "tasks": ["分工与交接", "Assignments and Handoffs"],
      "user_messages": ["用户消息", "User Messages"],
    },
    "storm": {
      "articles": ["带来源引用的研究稿件", "Research Drafts with Source Citations"],
      "campaign": ["项目研究进度", "Project Research Progress"],
      "feedback": ["科研限制与修改建议", "Research Constraints and Revision Suggestions"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "results": ["科研步骤的原生结果", "Research Step Results"],
      "retrievals": ["检索事实与空结果/失败记录", "Retrieval Results and Failures"],
      "sources": ["实际取得的来源片段", "Retrieved Source Excerpts"],
      "user_messages": ["用户消息", "User Messages"],
      "work_items": ["按科研阶段分派的任务", "Tasks by Research Stage"],
    },
    "virtual_lab": {
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "user_messages": ["用户消息", "User Messages"],
    },
    "xean": {
      "campaign": ["科研目标完成记录", "Research Goal Completion Records"],
      "checks": ["四类检查与命题提取记录", "Checks and Proposition Extraction"],
      "facts": ["已采纳数学结果图", "Accepted Mathematical Results Graph"],
      "filings": ["数学笔记索引补充", "Mathematical Note Index Additions"],
      "goal": ["项目目标阶段", "Project Goal Phase"],
      "notes": ["数学笔记与依赖图", "Mathematical Notes and Dependency Graph"],
      "proof_tasks": ["仅供独立证明的陈述与前提", "Statements and Premises for Independent Proof"],
      "proofs": ["独立重构证明", "Independently Reconstructed Proofs"],
      "proposals": ["事实采纳提案与尝试身份", "Fact Adoption Proposals and Attempt IDs"],
      "review_feedback": ["提案驳回与补充说明", "Proposal Rejections and Clarifications"],
      "review_tasks": ["科研检查任务", "Research Verification Tasks"],
      "user_messages": ["用户消息", "User Messages"],
    },
  };
  const i18n = globalThis.CordateI18n;
  i18n.register({
    '向「{material}」提交记录': 'Add a record to {material}',
    '{material}详情': '{material} details',
    '提交到{material}': 'Submit to {material}',
    '导出「{material}」的全部可导出记录': 'Export all available records from {material}',
  });

  i18n.templateMaterialName = (profile, key, fallback) => {
    if (!profile?.template) return fallback;
    const template = ['api', 'demo'].includes(profile.template) ? 'research' : profile.template;
    if (!Object.hasOwn(names, template) || !Object.hasOwn(names[template], key)) return fallback;
    const [source, translated] = names[template][key];
    if (profile.material_labels?.[key] !== source || (fallback !== key && fallback !== source)) return fallback;
    return i18n.locale() === 'en' ? translated : source;
  };
})();
