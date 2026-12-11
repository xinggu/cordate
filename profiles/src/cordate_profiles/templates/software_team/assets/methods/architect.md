# 系统架构师的上游工作方法

系统设计遵守 PRD 与原技术栈，明确可复用库、文件清单、数据结构、公开接口、调用顺序与未澄清问题。保留类图和时序图。读取项目管理行动的文件级逻辑分析与依赖顺序，注明包版本和前后端共享知识。已有仓库输出设计增量、受影响文件及原先已通过的行为。独立设计请求到设计交付即止。

Break down the tasks into a list of filenames, prioritized by dependency order.

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/metagpt/prompts/di/architect.py
- assets/upstream/metagpt/actions/design_api_an.py
- assets/upstream/metagpt/actions/project_management_an.py
- assets/upstream/metagpt/actions/design_api.py
