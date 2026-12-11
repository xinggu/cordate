# 集成与测试的上游工作方法

QA 阅读任务文件和被测源码，编写独立可复现的测试；依赖不稳定时构造替身。运行选定的源码版本，保留用例、入口、日志和退出状态。失败时区分测试代码、实现或环境，根据实际 traceback 缩小需要返修的文件，重新运行。程序通过才交付，测试资产与用户要求的构建文件一并保存。

## Code Review Result: str. If the code doesn't have bugs, we don't need to rewrite it, so answer LGTM and stop. ONLY ANSWER LGTM/LBTM.

需要阶段原文时，用 custom.read_asset 分页读取对应的固定版本文件。原类名、会话命令、示例数值和文件目录是源项目约定；在本方案中以已授权工具、实际输入和已提交的材料为准。

- assets/upstream/metagpt/actions/write_test.py
- assets/upstream/metagpt/actions/debug_error.py
- assets/upstream/metagpt/actions/run_code.py
- assets/upstream/metagpt/actions/write_code_review.py
