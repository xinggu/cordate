# 可选执行端包

此目录独立提供 `cordate-executors`，只依赖公共核心接口。主包不导入它，宿主模式可完全不安装此包。

在源码包根目录安装：

```bash
python -m pip install -e '.[all]'
python -m pip install -e ./executors
```

四种适配器：Codex CLI、Claude Code CLI、DeepSeek 官方 harness SDK、Pi SDK（含 Goal 扩展）。DeepSeek SDK 可额外安装：

```bash
python -m pip install -e './executors[deepseek]'
```

选择 Pi 后，在运行模型的节点检查 OAuth，刷新模型目录，再为需要持续攻关的角色选择 Goal。同一 Pi 进程的断流重试会自动携带符合条件的完整加密推理项。进程重启后，本项目可从已保存的会话开始新一轮。Xean 从 SQLite 接回原提交的两种实测结果见下列说明。[安装后配置](../docs/executors.md#pi-安装后配置) · [Xean Pi Durable 与进程重启](../docs/executors.md#xean-pi-durable-与进程重启)

外部 CLI、模型权限与账号凭证由使用者提供。支持范围、真实能力检查、OAuth 和断线恢复见主项目 `docs/executors.md`。源码不包含账户凭证。
