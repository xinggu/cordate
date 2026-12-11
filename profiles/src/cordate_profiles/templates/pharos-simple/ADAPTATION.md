# pharos-simple 的改写范围

以同目录级的 [Pharos 模板](../pharos/README.md) 为底本。本案例扩展了猜想留言板、按岗位委派的研究任务和六个角色。科研方法与原生材料的对应关系见 [Pharos 适配说明](../pharos/ADAPTATION.md)。

原有四个角色使用 `prompts/native_*.md`，六个新增角色使用同名提示词。改写参考 MathFlow 的 `src/mathflow/manuscript_prompts`，逐角色列出必读材料、科研动作和交付条件；共用字段及提案、晋升和复查步骤放在 [原生状态协议](assets/adapter/native-state.md)。MathFlow 在这里提供文字风格，材料接口和文件布局沿用 Cordate。

[上游清单](assets/upstream/manifest.json) 所列的契约、技能、提示词与许可原文继续随模板分发。角色可按权限查阅技能；启用的角色由 `characters/*.yaml` 定义。
