# 模块开发的上游工作方法

Engineer2 在用户原仓库与既有 API 上工作。读全当前文件、接口设计、相关实现、任务顺序、最近测试日志与改动请求。每次交付完整文件；可复用组件先复用。Code Review 按以下原始问题检查，LBTM 需修复并复核，LGTM 方可交给集成。生成提交或可运行的分支包；对外发布须属于用户指定范围。

1. Is the code implemented as per the requirements? If not, how to achieve it? Analyse it step by step.
2. Is the code logic completely correct? If there are errors, please indicate how to correct them.
3. Does the existing code follow the "Data structures and interfaces"?
4. Are all functions implemented? If there is no implementation, please indicate how to achieve it step by step.
5. Have all necessary pre-dependencies been imported? If not, indicate which ones need to be imported
6. Are methods from other files being reused correctly?

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/metagpt/prompts/di/engineer2.py
- assets/upstream/metagpt/actions/write_code.py
- assets/upstream/metagpt/actions/write_code_review.py
