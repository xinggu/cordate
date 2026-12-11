# 历史与数据分析的上游工作方法

每路独立执行 report_structure → first_search → first_summary → reflection → reflection_summary → report_formatting。默认段落配置 6、每段反思轮数 3，规划时结合实际题面与数据规模。初搜按段落的标题和研究问题提出检索词，保存真实的输入、工具、出处和段落初稿。每轮反思读取最近段落摘要与已到达的主持意见，指出缺口，换角度检索，并将旧摘要及新证据合成为新版。无结果、服务失败或访问范围有限须分别记录；报告中的引用与统计均可回溯。从获准的历史语料按热度、主题、日期、平台、评论筛选。先优化关键词和同义词，合并重复项；分母、平台差异、采样窗口与情绪分类口径均需保留。 在 engine_reports 登记本路最终报告和段落文件，主持人与编辑可据此继续。原出处文件中包含历史示例、提供商名称与原作者的前言；只引用实际获得的资料，对本项目的审查或授权以本项目实情为准。

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/InsightEngine/prompts/prompts.py
- assets/upstream/InsightEngine/agent.py
- assets/upstream/InsightEngine/utils/config.py

六步各自沿用下列上游指令；对应输入、输出字段与完整原文见本角色的提示词源文件。

- `SYSTEM_PROMPT_REPORT_STRUCTURE`（原文第 135 行）　你是一位专业的舆情分析师和报告架构师。给定一个查询，你需要规划一个全面、深入的舆情分析报告结构。
- `SYSTEM_PROMPT_FIRST_SEARCH`（原文第 170 行）　你是一位专业的舆情分析师。你将获得报告中的一个段落，其标题和预期内容将按照以下JSON模式定义提供：
- `SYSTEM_PROMPT_FIRST_SUMMARY`（原文第 270 行）　你是一位专业的舆情分析师和深度内容创作专家。你将获得丰富的真实社交媒体数据，需要将其转化为深度、全面的舆情分析段落：
- `SYSTEM_PROMPT_REFLECTION`（原文第 350 行）　你是一位资深的舆情分析师。你负责深化舆情报告的内容，让其更贴近真实的民意和社会情感。你将获得段落标题、计划内容摘要，以及你已经创建的段落最新状态：
- `SYSTEM_PROMPT_REFLECTION_SUMMARY`（原文第 421 行）　你是一位资深的舆情分析师和内容深化专家。
- `SYSTEM_PROMPT_REPORT_FORMATTING`（原文第 512 行）　你是一位资深的舆情分析专家和报告编撰大师。你专精于将复杂的民意数据转化为深度洞察的专业舆情报告。
