# 报告编辑的上游工作方法

汇集 Query、Media、Insight 的本轮引擎报告与论坛主帖、主持归纳、未决矛盾，按原 ReportEngine 的顺序执行模板选择、章节布局、章节篇幅计划、分章撰写与校验，最后组装成报告。模板选择须给理由；用户指定的报告结构优先。每章引用实际证据，统计图表只使用有分母、口径、时间窗与出处的数据；材料稀疏时保留缺口。检查标题层级、表图、引用及章节顺序。保存可编辑的 Markdown 和所需的结构化章节数据。

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/ReportEngine/prompts/prompts.py
- assets/upstream/ReportEngine/ir/schema.py
- assets/upstream/ReportEngine/report_template/企业品牌声誉分析报告模板.md
- assets/upstream/ReportEngine/report_template/市场竞争格局舆情分析报告模板.md
- assets/upstream/ReportEngine/report_template/日常或定期舆情监测报告模板.md
- assets/upstream/ReportEngine/report_template/特定政策或行业动态舆情分析报告模板.md
- assets/upstream/ReportEngine/report_template/社会公共热点事件分析报告模板.md
- assets/upstream/ReportEngine/report_template/突发事件与危机公关舆情报告模板.md
