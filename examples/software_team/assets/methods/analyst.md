# 数据分析师的上游工作方法

先辨明用户要的是原文答案、数据收集还是可复验分析；文档问题先阅读，计算任务先检查输入数据与列类型、缺失值，再按依赖执行分析。程序、实际执行状态和输出共同交接。调试后使用同一数据重跑，并核实生成的图表或导出文件。

**Code written**:
{code}

**Execution status**: {status}
**Execution result**: {result}

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/metagpt/prompts/di/data_analyst.py
- assets/upstream/metagpt/prompts/di/write_analysis_code.py
