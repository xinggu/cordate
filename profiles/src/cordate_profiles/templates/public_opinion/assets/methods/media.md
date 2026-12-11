# 媒体调查的上游工作方法

每路独立执行 report_structure → first_search → first_summary → reflection → reflection_summary → report_formatting。默认段落配置 5、每段反思轮数 2，规划时结合实际题面与数据规模。初搜按段落的标题和研究问题提出检索词，保存真实的输入、工具、出处和段落初稿。每轮反思读取最近段落摘要与已到达的主持意见，指出缺口，换角度检索，并将旧摘要及新证据合成为新版。无结果、服务失败或访问范围有限须分别记录；报告中的引用与统计均可回溯。区分网页报道、标题、截图、转写和实际可见的画面；记录媒介、时间码与观察。 在 engine_reports 登记本路最终报告和段落文件，主持人与编辑可据此继续。原出处文件中包含历史示例、提供商名称与原作者的前言；只引用实际获得的资料，对本项目的审查或授权以本项目实情为准。

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/MediaEngine/prompts/prompts.py
- assets/upstream/MediaEngine/agent.py
- assets/upstream/MediaEngine/utils/config.py

六步各自沿用下列上游指令；对应输入、输出字段与完整原文见本角色的提示词源文件。

- `SYSTEM_PROMPT_REPORT_STRUCTURE`（原文第 123 行）　你是一位深度研究助手。给定一个查询，你需要规划一个报告的结构和其中包含的段落。最多5个段落。
- `SYSTEM_PROMPT_FIRST_SEARCH`（原文第 139 行）　你是一位深度研究助手。你将获得报告中的一个段落，其标题和预期内容将按照以下JSON模式定义提供：
- `SYSTEM_PROMPT_FIRST_SUMMARY`（原文第 185 行）　你是一位专业的多媒体内容分析师和深度报告撰写专家。你将获得搜索查询、多模态搜索结果以及你正在研究的报告段落，数据将按照以下JSON模式定义提供：
- `SYSTEM_PROMPT_REFLECTION`（原文第 265 行）　你是一位深度研究助手。你负责为研究报告构建全面的段落。你将获得段落标题、计划内容摘要，以及你已经创建的段落最新状态，所有这些都将按照以下JSON模式定义提供：
- `SYSTEM_PROMPT_REFLECTION_SUMMARY`（原文第 298 行）　你将获得搜索查询、搜索结果、段落标题以及你正在研究的报告段落的预期内容。
- `SYSTEM_PROMPT_REPORT_FORMATTING`（原文第 322 行）　你是一位资深的多媒体内容分析专家和融合报告编辑。你专精于将文字、图像、数据等多维信息整合为全景式的综合分析报告。
