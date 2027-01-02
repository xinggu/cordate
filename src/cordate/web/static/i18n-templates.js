'use strict';

(() => {
  const names = new Map([
    ['blank', ['单研究者', 'Single Researcher']],
    ['research', ['通用研究', 'General Research']],
    ['review-and-finalize', ['复核与定稿', 'Review and Finalize']],
    ['paper-simplification', ['数学论文简化 · 逐节改写与独立审核', 'Mathematics Paper Simplification · Section-by-Section Revision and Independent Review']],
    ['paper-handoffs', ['数学论文简化 · 工单与交接卡', 'Mathematics Paper Simplification · Work Orders and Handoff Cards']],
    ['software_team', ['大型程序开发', 'Large-Scale Software Development']],
    ['film_crew', ['短片制作', 'Short Film Production']],
    ['public_opinion', ['舆情分析', 'Public Opinion Analysis']],
  ]);
  const mathematicsRoles = {
    helper: ['研究助手', 'Research Assistant'],
    main: ['研究协调员', 'Research Coordinator'],
    verifier: ['独立核验员', 'Independent Verifier'],
    worker: ['数学研究员', 'Mathematics Researcher'],
  };
  // Exact source labels scope the overlay to titles shipped with each template.
  const rolesByTemplate = {
    blank: {
      researcher: ['研究者', 'Researcher'],
    },
    research: {
      coordinator: ['任务协调主控', 'Task Coordinator'],
      researcher: ['研究者', 'Researcher'],
      reviewer: ['审核者', 'Reviewer'],
    },
    'review-and-finalize': {
      editor: ['整理员', 'Editor'],
      presentation_reviewer: ['表达复核员', 'Presentation Reviewer'],
      source_reviewer: ['资料复核员', 'Source Reviewer'],
    },
    aletheia: {
      coordinator: ['研究协调', 'Research Coordinator'],
      generator: ['生成证明', 'Proof Generator'],
      reviser: ['修订证明', 'Proof Reviser'],
      verifier: ['独立验证', 'Independent Verifier'],
    },
    danus: mathematicsRoles,
    film_crew: {
      artist: ['分镜与画面', 'Storyboard and Visuals Artist'],
      editor: ['剪辑与交付', 'Editor and Delivery Lead'],
      lead: ['导演', 'Director'],
      writer: ['编剧', 'Screenwriter'],
    },
    'paper-simplification': {
      coordinator: ['论文流程协调员', 'Paper Workflow Coordinator'],
      reviewer: ['独立审核员', 'Independent Reviewer'],
      simplifier: ['简化员', 'Proof Simplifier'],
    },
    'paper-handoffs': {
      coordinator: ['论文流程协调员', 'Paper Workflow Coordinator'],
      reviewer: ['独立审核员', 'Independent Reviewer'],
      simplifier: ['简化员', 'Proof Simplifier'],
    },
    pharos: mathematicsRoles,
    'pharos-simple': {
      ...mathematicsRoles,
      conjecture_prover: ['猜想证明员', 'Conjecture Prover'],
      conjecture_refuter: ['猜想反驳员', 'Conjecture Refuter'],
      independent_researcher: ['独立研究员', 'Independent Researcher'],
      numeric_checker: ['数值验证员', 'Numerical Verifier'],
      numeric_explorer: ['数值提猜想员', 'Numerical Conjecture Researcher'],
      subordinate_researcher: ['从属研究员', 'Supporting Researcher'],
    },
    public_opinion: {
      insight: ['历史与数据分析', 'Historical and Data Analyst'],
      lead: ['论坛主持人', 'Forum Moderator'],
      media: ['媒体调查', 'Media Researcher'],
      news: ['新闻调查', 'News Researcher'],
      reporter: ['报告编辑', 'Report Editor'],
    },
    sciagents: {
      coordinator: ['原生科研流程协调者', 'Research Workflow Coordinator'],
      critic: ['critic', 'Critic'],
      expander: ['expander', 'Research Expander'],
      experimental: ['experimental', 'Experimental Researcher'],
      modeling: ['modeling', 'Modeling Researcher'],
      ontologist: ['ontologist', 'Ontologist'],
      scientist: ['scientist', 'Scientist'],
    },
    software_team: {
      analyst: ['数据分析师', 'Data Analyst'],
      architect: ['系统架构师', 'Systems Architect'],
      developer: ['模块开发', 'Module Developer'],
      integrator: ['集成与测试', 'Integration and Test Engineer'],
      lead: ['团队负责人', 'Team Lead'],
      product: ['产品经理', 'Product Manager'],
    },
    storm: {
      coordinator: ['research coordinator', 'Research Coordinator'],
      expert: ['expert', 'Subject-Matter Expert'],
      interviewer: ['interviewer', 'Interviewer'],
      interviewer_plain: ['plain interviewer', 'Plain Interviewer'],
      lead_writer: ['lead_writer', 'Lead Writer'],
      outline_drafter: ['outline_drafter', 'Outline Drafter'],
      outline_refiner: ['outline_refiner', 'Outline Reviewer'],
      perspectives: ['perspectives', 'Perspective Researcher'],
      polisher: ['polisher', 'Copy Editor'],
      query_writer: ['query_writer', 'Query Writer'],
      related_topics: ['related_topics', 'Related Topics Researcher'],
      section_writer: ['section_writer', 'Section Writer'],
    },
    virtual_lab: {
      coordinator: ['meeting coordinator', 'Meeting Coordinator'],
      principal_investigator: ['Principal Investigator', 'Principal Investigator'],
      scientific_critic: ['Scientific Critic', 'Scientific Critic'],
      signal_scientist: ['Signal Processing Scientist', 'Signal Processing Scientist'],
      statistician: ['Statistician', 'Statistician'],
    },
    xean: {
      coordinator: ['coordinator', 'Coordinator'],
      correctness: ['correctness', 'Correctness Reviewer'],
      explorer: ['explorer', 'Explorer'],
      proof: ['proof', 'Proof Researcher'],
      reconstruction: ['reconstruction', 'Proof Reconstruction Researcher'],
      requirements: ['requirements', 'Requirements Analyst'],
      source: ['source', 'Source Researcher'],
      statement: ['statement', 'Statement Reviewer'],
    },
  };
  const i18n = globalThis.CordateI18n;

  i18n.templateName = item => {
    if (!item.path && i18n.locale() === 'en') {
      const translation = names.get(item.id);
      if (translation?.[0] === item.name) return translation[1];
    }
    return item.name;
  };

  i18n.templateRoleName = (template, id, source) => {
    if (i18n.locale() !== 'en' || !Object.hasOwn(rolesByTemplate, template)) return;
    const roles = rolesByTemplate[template];
    if (Object.hasOwn(roles, id) && roles[id][0] === source) return roles[id][1];
  };
})();
