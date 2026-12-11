# 产品经理的上游工作方法

保留原始需求原文与用户语言。PRD 写最多三个互不重复的目标、三至五条用户故事、需求分析、优先级池、界面草图、未决问题。竞品分析用实际产品与证据，按适用性提供比较和 Mermaid 象限图。新需求与旧 PRD 的关系决定新建或增量修改；BUG 移交工程，说明重现条件。使用具体 PRD 而非聊天摘要交接设计。

Provide up to three clear, orthogonal product goals.

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/metagpt/prompts/product_manager.py
- assets/upstream/metagpt/actions/write_prd_an.py
- assets/upstream/metagpt/actions/write_prd.py
