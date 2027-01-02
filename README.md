# Cordate · 长程科研智能体框架

**简体中文** · [English](README.en.md)

![Cordate 浅绿色叶片标志](assets/brand/cordate-logo-preview.png)

Cordate 全称为 **Configurable Orchestration for Research with Distributed Agents and Task-state Environments**，是一个配置驱动的长程科研智能体框架。科研材料、角色分工、协作流程和执行权限都以可纳入版本管理的文件形式保存，由同一套核心负责运行调度、状态管理、联网同步，并提供本机网页工作台。

借助 Cordate，你可以搭建单角色的研究助手，也可以组织多角色、多节点、长程运行的科研项目。智能体可以由 Cordate 自带的独立执行端运行，也可以交给可信的宿主程序接管。

当前版本为 **v0.21.0**。项目标志、方形图标及使用说明见[品牌资产](assets/brand/README.md)。

**主要特性**

| 能力 | 说明 |
| --- | --- |
| 配置即科研流程 | 用 YAML 定义材料、角色、权限、提示词、Flow 和触发规则；网页表单与 YAML 共用同一套校验 |
| 工单与交接卡 | 可选 `workflow` 作者层：用工单、交接卡和值守规则写交接，支持 `title` / `description`、自定义 `input` / `output` 任务契约、用户 `guide`、输入引用 `pin` 与 `on_result` 对象 `map` 映射交接；加载时编译成原生材料、触发规则、角色授权和结项条件，只用原生 `triggers` 的配置行为不变 |
| 扁平任务协作 | 可选顶层 `tasks` 契约：一份任务材料承载任务类型、有限业务阶段、每阶段独立结果 schema 与去向（下一阶段/打回/完成/等待/转交）、系统生命周期与业务阶段分离、可随阶段/结果变化的优先级和历史、`dedicated`/`assigned`/`claimed` 派发与常驻实例任务后回归自主循环；不编译材料触发器、不建任务树，任务只引用证据、不代写业务材料 |
| 科研状态原生管理 | 支持图谱、列表、留言板三种材料，读写统一走 `state.*` 工具，提供字段级权限、提案审核、引用关联和历史追溯 |
| 任务中心与资格派发 | 将任务材料、触发名额和执行回执统一投影为任务中心视图；支持能力标签、允许角色/模型/执行端、任务级资格过滤、Coordinator 受控派发；实例组可用 `claimable` 配置是否允许被动认领，任务可用 `max_claims` 限制同时有效认领数，`count` 常驻组与显式开启的 `max_concurrent` 组都可通过 `task.available`/`task.claim` 认领 `passive_claim` 任务 |
| 可靠的长程运行 | 每次调用前核验模型和后端能力，支持预算与限额、会话续接、Flow 等待反馈、退出确认和失败恢复 |
| Host 共享工作目录 | 节点本地 `deployment.shared_folders` 可向 host 实例组授予真实共享工程目录，用于软件开发、编译、测试与 Git 协作；路径/模式/`CORDATE_SHARED_*` 环境变量注入提示词与执行环境，保留实例私有 workspace，`shared_files` 继续负责附件与交付物交换；host 授权为协作约定而非沙箱 |
| 多节点协作 | 基于 iroh 直连或中继同步共享状态，支持邀请加入、写入签名、检查点恢复和离线暂存 |
| 可插拔执行端 | 支持 Codex、Pi、Claude Code 和 DeepSeek Harness，也可交由可信的宿主程序接管执行 |
| 可复用模板 | 内置多套科研参考配置和团队模板，可以直接使用，也可以在配置库中复制后另行定制 |

## 1. 安装与第一次运行

Cordate 需要 **Python 3.11 或更高版本**。命令行入口是 `cordate`，Python 包名也是 `cordate`，核心发行包名为 `cordate-core`。

在源码根目录运行：

```bash
python scripts/bootstrap.py
```

该脚本会在项目根目录创建 `.venv`，并安装核心、网页工作台、MCP 支持、iroh 网络、可选执行端和参考模板包。它不会安装 Codex、Claude Code 这类外部 CLI，也不会下载模型或保存账户凭证；实际研究所需的执行端和模型，请另行配置并登录。

需要缩小安装范围时，可以加上对应参数：

| 命令 | 安装内容 | 适用场景 |
| --- | --- | --- |
| `python scripts/bootstrap.py` | 全部组件 | 本机独立运行、联网协作和使用模板 |
| `python scripts/bootstrap.py --host-only` | 核心、网页工作台、宿主桥接和模板（不含独立执行端与 iroh） | 由宿主程序驱动执行 |
| `python scripts/bootstrap.py --core-only` | 仅核心 | 只使用 Python 库或运行演示 |

使用 `--core-only` 时仍可运行内置演示，但不会安装网页工作台依赖。要在浏览器中查看或运行项目，请使用默认安装或 `--host-only`。如果采用了不含 iroh 的安装方式，联网项目还需要补装 `network` 可选依赖，具体命令见[命令行与项目创建](docs/cli.md)。

### 运行内置演示

内置演示不需要 API Key，也不会调用语言模型。它会通过真实核心接口走完两轮研究 Flow，中间调用一次数值工具、提交一条提案并由一次性审核角色完成审核，最后完成任务、停止项目，用来确认安装和框架装配是否正常。

Linux / macOS：

```bash
export CORDATE_LANG=zh-CN
.venv/bin/cordate demo --workspace workspace/demo
.venv/bin/cordate run workspace/demo
```

Windows PowerShell：

```powershell
$env:CORDATE_LANG = "zh-CN"
.venv\Scripts\cordate.exe demo --workspace workspace\demo
.venv\Scripts\cordate.exe run workspace\demo
```

运行后打开 <http://127.0.0.1:8765> 即可查看结果。演示结束时，页面会显示已关闭的实例、事实、提案和已完成任务，这是预期结果；完整报告保存在 `workspace/demo/artifacts/reports/demo-report.json`。如果需要重新运行，请换一个新的空目录。

`cordate demo` 只用于演示和自检，不能代表真实模型的科研能力。开展实际研究请按第 3 节的流程创建项目。

### 界面与产出语言

工作台界面可以在简体中文和英文之间切换。命令行和工作台 MCP 的界面语言由环境变量 `CORDATE_LANG` 控制，可设为 `zh-CN` 或 `en`。

智能体生成的研究正文由另一项配置控制：创建课题时可以传入 `--output-language`，也可以编辑课题根目录下 `project.yaml` 中的 `output_language`。详见[科研产出语言](docs/configuration.md#科研产出语言)。

中英文版本如何同步维护，见[中英双语维护](docs/localization.md)。

## 2. 核心概念

### 2.1 配置：把科研流程写进文件

一个课题对应一个目录，研究题面、采用的智能体方案和研究状态都保存在其中，便于版本管理和整体迁移。常见目录结构如下：

| 路径 | 职责 |
| --- | --- |
| `project.yaml` | 课题标识、名称、科研题面，以及可选的科研产出语言 |
| `agent-profiles/<方案标识>/agents.yaml` | 运行默认值、共同触发规则、总限额、本节点部署、实例组、执行端和模型 |
| `agent-profiles/<方案标识>/states/*.yaml` | 状态材料、字段说明、共享范围和状态流转规则 |
| `agent-profiles/<方案标识>/characters/*.yaml` | 角色职责、材料权限、工具、执行方式、循环和完成条件 |
| `agent-profiles/<方案标识>/flows/*.yaml` | Flow 步骤、提示词、执行模式、会话衔接、上下文选取和限额 |
| `agent-profiles/<方案标识>/prompts/*.md` | 角色提示词和步骤提示词 |
| `agent-profiles/<方案标识>/assets/**` | 研究规则、方法说明和参考资料 |
| `agent-profiles/<方案标识>/tools/*.md`、`tools/scripts/` | 确需自定义的科研工具说明、输入输出 Schema 和实现 |
| `research-state/<方案标识>/` | 该方案的状态数据库、附件和会话数据 |
| `.cordate/` | 本机私有运行数据、节点身份和操作员凭证 |

材料、角色和 Flow 的标识就是各自的文件名，工具和配置都以这个文件名为准。标识只能使用英文字母、数字、下划线、点和短横线，须以英文字母或数字开头，不能包含空格；显示名称仍可使用中文，也可以留空（留空时使用标识）。在名称前的标识输入框中改名并保存时，系统会同步更新所有结构化引用。YAML 文件和网页表单共用同一套校验规则。

配置时只需写明实际选择和非默认的差异。模型、执行端、思考程度等共同默认值统一写在 `deployment.defaults` 中，实例组只覆盖有差异的项；共享范围、新会话、单轮或持续循环这些默认行为都可以省略。循环间隔和每日定时可在 `execution.loop` 中设置，并可由实例组覆盖。默认执行环境仅提供受控 Cordate 工具；需要可信本机完全放开原生 shell、文件和网络能力时，可显式设置 `execution.environment: host` 并在本机允许。加载器会在内部补齐默认值，但绝不会把内部字段写回用户的 YAML 文件。最小配置和默认值说明见[配置入门](docs/configuration.md)。

日常科研状态一律用原生材料保存。只有外部检索、数值计算、形式证明这类原生配置做不了的操作，才需要在 `tools/` 下编写工具脚本，详见[配置自带科研工具与脚本](docs/project-tools.md)。

### 2.2 材料、权限与提案

科研记录保存在**状态材料**中。材料有三种呈现形式：`graph`（图谱）、`list`（列表）和 `message_board`（留言板），字段、状态、引用关系和共享范围都在 `states/*.yaml` 中定义。角色统一通过 `state.*` 工具读写材料，不直接访问底层数据库。

材料权限分为 `read`、`write` 和 `propose`，还可以按记录、字段、动作和状态转换进一步收窄。对于需要审核后才能生效的材料，提交方先用 `state.propose` 提交候选，再由有审核权限的角色调用 `state.set_status`，把**同一条记录**原子地转为正式状态；原记录、修订历史和替换关系都会保留。详见[状态权限](docs/permissions.md)、[状态接口](docs/state-api.md)和[材料内提案示例](docs/material-proposals.md)。

材料的共享范围可以设为项目共享、节点私有或实例私有。只有项目共享材料会参与跨节点同步和课题进展交接；同一节点内，有权限的实例可以共用节点私有材料；实例私有材料则只属于单个实例。

每个课题还有一份由系统维护的项目目标状态。课题总览会显示当前阶段，执行提示词会自动带入目标状态，以及角色有权读取的阶段信息。如果需要按阶段安排角色启停，可以在配置库的「项目目标」中配置阶段；最终验收完成后，运行器会停止全部角色。

### 2.3 角色、触发与执行

角色定义科研职责、可读写的材料、可用工具、执行方式和完成条件。角色本身不指定启动方式，本节点如何承接工作由**实例组**决定：

- `count`：在本节点维持指定数量的常驻实例。
- `max_concurrent`：按待办数量并发承接由触发规则产生的工作，适合按需启动的角色。

触发规则统一写在 `agents.yaml` 的 `triggers` 中，包括来源材料、匹配条件、目标角色和名额。一条记录从不匹配变为匹配（包括新建时就匹配）时，状态提交会生成一次触发发生项，并按角色分配全网名额。实例只会收到绑定记录中自己有权读取的字段，字段筛选直接复用现有权限，不会把整份材料直接交给模型。详见[任务与事件触发](docs/triggers.md)。

执行方式有三种：单轮、原生 Goal 和 Flow。Flow 可以把多个步骤及其提示词、执行端和会话衔接编排成一套可复用流程。需要多轮审核时，可以使用「等待反馈 · 单轮」步骤，收到反馈后再继续修订或定稿。支持会话续接的执行端，还能在连续轮次以及同一条 Flow 的步骤之间沿用同一个会话。

角色之间通过 `task.delegate` 登记任务并触发承办角色，通过 `task.reply` 提交绑定到当前任务和材料版本的正式结论。一条交接可以配置为等待全部承办方、只等指定角色、采用首份有效结论，或等待同一结论获得过半支持；任务讨论还可以点名唤醒正在等待的角色。详见[配置与角色交接](docs/configuration.md)和[运行规则](docs/runtime.md)。

任务材料还可以声明可选的 `required_capabilities`、`allowed_roles`、`allowed_models`、`allowed_executors`、`dispatch_mode` 和 `max_claims`。运行器在生成候选和准备执行前按操作员声明的角色/实例组能力标签复核资格，不满足条件的实例组不能承接。实例组可用 `claimable` 决定能否被动认领（缺省 `count` 常驻组允许、`max_concurrent` 组不允许，显式布尔值可覆盖）：`passive_claim` 任务由可认领的 `count` 常驻实例主动认领；显式 `claimable: true` 的 `max_concurrent` 组会按容量创建未绑定认领工作实例，首轮认领、下一轮执行。`task.available` 和 `task.claim` 不会被 `tools: all` 自动启用，需要显式选择。`max_claims` 限制同一任务跨全部匹配触发事件、角色和席位同时有效的认领数，不是累计次数；每实例同一时间仍只执行一个任务，且没有独立 claim TTL。详见[任务中心与资格派发](docs/task-center.md)。

每次调用模型前，模型、执行来源和后端能力都要通过准入检查：执行端先做预检，运行器在取得共同确认的执行授权后，才会发起这一轮调用；共同策略发生变化时会重新核验。预算、限额、停止和恢复都由运行器统一管理。在前一个 worker 被确认真正退出之前，运行器不会重叠启动新的 worker；确认退出后，即使业务结果或用量记录尚未补齐，也会按配置进入下一轮。

### 2.4 本机工作台

运行 `cordate run <课题目录>` 会启动本机网页工作台，默认地址是 <http://127.0.0.1:8765>；也可以直接运行 `cordate workbench`，只打开工作台首页。主要入口如下：

- **课题总览**：查看研究题面、项目目标状态、材料进展和运行控制。
- **任务中心**：只读汇总跨模板的任务、触发名额、执行与审核状态；可按状态、角色、派发模式和可领性筛选，并查看能力标签、允许模型/执行端、认领上限、资格候选与 `claim_state` 申领徽章。详见[任务中心与资格派发](docs/task-center.md)。
- **研究状态**：用图谱、列表或留言板浏览共享材料，支持筛选、查看历史、分页、浏览图谱邻居和导出 JSON。
- **智能体配置库**：创建、复制和编辑角色、材料、任务交接、Flow 和提示词，也可以直接从模板添加角色或流程；点击页首标题即可给新建草稿或个人配置改名。
- **运行设置**：管理实例组、模型和执行端、节点资料、节点 Token、共享材料同步模式和联网发布记录。
- **实例对话**：查看各实例的运行历史和公开输出，向实例发送「下一轮」指令或即时消息。
- **共享文件夹与文件材料**：浏览、上传、下载并映射本机同步目录；即使没有启动智能体，也能正常同步。
- **开发者页面**：运行 `cordate workbench --developer`，可以按方案、角色和步骤查看并调整提示词、材料目录和权限，也可以核对各执行端的实际请求样例。

在 macOS 上，使用同一系统账户的受支持浏览器直连本机工作台时，会自动进入管理模式；其他客户端可以用课题目录下的 `.cordate/operator.token` 登录。工作台的详细操作见[命令行与工作台说明](docs/cli.md)。

## 3. 创建研究项目

### 从工作台创建

打开工作台首页，点「创建项目」，填写研究题面，再选择一套智能体配置。创建前可以预览这套配置使用的执行端、模型、思考程度和各实例组容量；创建完成后，还能在「运行设置 → 模型与实例」中按本节点实际情况随时调整。

首页的「创建智能体」用来管理可复用的智能体配置库；「加入项目」用来粘贴邀请码，加入已有课题。通过 Codex 等宿主插件创建课题时，系统会先预览配置和题面，确认之后才会真正创建，详见[在对话中创建课题](docs/host.md#在对话中创建课题)。

### 从命令行创建

使用虚拟环境中的 `cordate` 命令：

```bash
.venv/bin/cordate init workspace/my-research \
  --template pharos --model YOUR_MODEL_ID \
  --problem "研究一个明确的数学问题。" \
  --output-language zh-CN
.venv/bin/cordate validate workspace/my-research
.venv/bin/cordate doctor workspace/my-research
.venv/bin/cordate run workspace/my-research --open-idle
```

- `init` 用于创建新课题，目标目录必须为空；它只写入配置，不会启动模型。
- `--model` 必须填当前环境里实际可用的模型 ID。模板可能预设了默认审核模型或执行端，但不会核验你的账户是否有权调用该模型。
- `validate` 校验完整配置；`doctor` 检查依赖和本机执行端，不会发起任何计费调用。
- `run --open-idle` 启动工作台，等你核对配置后手动开始；直接运行 `cordate run workspace/my-research` 则会按配置自动推进。

常用参考模板示例：

```bash
.venv/bin/cordate init workspace/pharos --template pharos --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/pharos-simple --template pharos-simple --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/danus --template danus --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/xean --template xean --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/virtual-lab --template virtual_lab --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/storm --template storm --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/sciagents --template sciagents --model YOUR_MODEL_ID
.venv/bin/cordate init workspace/aletheia --template aletheia --model YOUR_MODEL_ID
```

也可以从通用的 `api` 模板起步：

```bash
.venv/bin/cordate init workspace/my-research --template api --model YOUR_MODEL_ID
.venv/bin/cordate validate workspace/my-research
.venv/bin/cordate doctor workspace/my-research
.venv/bin/cordate run workspace/my-research --no-auto-drive
```

`api` 模板不会预置研究任务。第一次用 `--no-auto-drive` 启动后，请使用操作员凭证，向节点的 `POST /api/state/append` 分别提交一条 `task_kind: research` 任务和一条 `task_kind: project_completion` 任务，然后停止进程，再次运行 `cordate run`。完整请求体和操作步骤见 [API 模板](docs/cli.md#api-模板)。

### 选择执行端

独立执行端作为可选包单独安装，使用宿主模式时也可以完全不装。各执行端的接入方式如下：Codex 使用 App Server 多会话适配器，Pi 使用官方 SDK 和 Goal 扩展，DeepSeek 使用官方 Harness SDK，Claude Code 沿用原生 CLI 登录和历史会话续接。Pi 的安装、OAuth 登录、模型目录刷新，以及断流后重试加密推理项的机制，详见[执行端说明](docs/executors.md)。

模型调用的费用、运行时长和硬限额，取决于所选后端实际支持的能力。如果执行端无法证明某项硬限额确实有保障，运行器会明确拦截，或者提示你取消这项限制，绝不会把单次请求的输出上限当作项目预算。详见[运行规则](docs/runtime.md)。

## 4. 参考配置与团队模板

所有参考科研案例都只用原生状态材料、角色、权限、任务与提示词实现，不需要专用的运行扩展。参考模板已统一使用顶层 `tasks:` 任务协作模型；通用的 `research` 与 `api` 模板仍演示 proposal、Flow 和触发规则。原项目的提示词、研究方法和许可证随模板一并归档，运行提示词已适配当前的 `state.*` 与任务工具接口；每个案例的完整对应关系见[参考配置指南](docs/reference-profiles.md)。

| 模板 | 方向与特点 |
| --- | --- |
| `pharos` | 数学研究任务协作：事实审核任务、路线规划、辅助探索、逐轮报告和完整检查点 |
| `pharos-simple` | Pharos 的派生模板：在任务协作底座上新增猜想留言板、十个科研角色与猜想任务 |
| `danus` | 事实图审查与长程研究，侧重独立审核和修订闭环 |
| `xean` | 盲证与探索、验证交替进行：探索、四类检查与 `blind_review` 三阶段（命题提取、盲证、重构）均以任务协作 |
| `virtual_lab` | 科学家团队会议和个人会议，发言、总结与合并都用原生材料记录，协调者以发言任务组织议程 |
| `storm` | 多视角综述：访谈检索、提纲拟定、分节写作和证据核验，十一种科研任务按阶段协作 |
| `sciagents` | 由知识图谱驱动的科学假说生成、批评、建模和实验建议，六类任务交接十二个科学阶段 |
| `aletheia` | 数学证明生成、独立验证和修订，支持设置尝试次数上限，三类任务驱动生成—验证—修订闭环 |
| `paper-simplification` | 数学论文逐节简化和独立审核：单任务在简化与审核阶段间流转，审核员只能读稿件正文 |
| `paper-handoffs` | 同一流程的任务交接写法：稿件不再承载路由字段，协调员创建简化与审核任务，任务输入钉住稿件版本并拒绝过期审核 |
| `software_team` | 大型程序开发团队：需求、架构、开发、集成和验收 |
| `film_crew` | 短片制作团队：剧本、分镜、画面、剪辑和验收 |
| `public_opinion` | 舆情分析团队：并行调查、补充证据、编辑和报告验收 |
| `api` | 通用 API 示例模板，用来了解状态、提案、审核和 Flow 的工作方式 |
| `research` | 带轮次和限额示例的通用研究模板 |

`software_team`、`film_crew` 和 `public_opinion` 三套团队模板都使用统一 `tasks` 任务系统，配置了派发、返工和 `delivery` 验收权限。所需的外部工具和依赖见各模板的 README 以及[参考配置指南](docs/reference-profiles.md#工作台团队模板)。

## 5. 联网协作与宿主接入

### 多节点协作

默认情况下，课题只在一个本机节点上运行。需要多人或多节点协作时，由共同配置的发布者签发节点 Token，指定这个节点可以承担哪些角色，系统会自动预览这些角色合并后的材料读、写和提案权限。协作者用邀请码加入后，所有正式成员节点都会同步完整的共享状态；受权限限制的节点也沿用与单机版相同的单轮循环、Flow 和计量流程。

网络层基于 iroh，支持直连和中继通信，也支持中心化和去中心化两种共享材料同步模式。每条写入都由作者签名，可以离线暂存、重连后补交，最终顺序由仲裁节点确认。检查点、附件和地址分页都支持断点续传，科研主节点也可以安全移交。节点管理员是受信任的，可以直接查看本机数据库；智能体、网页和材料 API 仍受角色、Token 和逐材料权限的严格约束。

常用网络命令和协议细节见[网络协议](docs/network.md)和[CLI 指南](docs/cli.md)。

### 宿主模式与执行端

除了独立执行端，Cordate 还支持**宿主模式**：由用户信任的外部程序通过 Python SDK 或 HTTP 生命周期接口登记执行、启停会话、取消任务，并上报用量和最终状态。宿主模式不需要安装执行端包，但同样遵守角色、模型准入、工具、权限、会话和限额规则。

MCP 本身只负责向模型提供可调用的工具，既不能证明模型身份，也不能证明后端的执行生命周期，更不会自动提供常驻循环、原生 Goal、即时消息或严格隔离。如果要让轮次自动推进，应由可信的控制层在调用前完成登记、固定模型路由，并在取得执行授权后上报开始、结束、用量和会话等信息。详见[宿主 SDK 与 MCP](docs/host.md)和[运行规则](docs/runtime.md)。

macOS 本机的「Cordate 科研工作台」插件提供了一组快捷入口，可以打开工作台、查看课题概况、创建或加入项目、启停运行、浏览方案目录、更新模型价目和配置执行环境。安装和使用说明见[Mac 桌面插件](docs/host.md#mac-桌面插件)。

### 外部任务

课题节点的「外部任务」页面和 `/api/external/v1` 接口，可以把研究任务开放给外部智能体或协作者。任务发布者可以定义任务内容、执行说明、输出格式和可见性，并签发贡献者或审核者凭证；协作者既可以并行参与，也可以独占领取任务，然后上传交付文件，并根据审核意见提交修订版本。Cordate CLI 和 stdio MCP 适配器使用的是同一套 HTTPS API，详见[外部任务接口](docs/external-tasks.md)。

## 6. 开发、验证与打包

核心代码位于 `src/cordate/`，独立执行端位于 `executors/src/cordate_executors/`，参考模板发行包位于 `profiles/`，可运行的案例配置位于 `examples/`，测试套件位于 `tests/`。核心的单机路径和宿主路径不会导入执行端或 iroh，未启用的配置扩展也不会被加载。

运行测试：

```bash
.venv/bin/python scripts/run_tests.py
```

测试覆盖真实的 SQLite 提交、独立工具进程、HTTP 接口、与官方 MCP 客户端的互通，以及本机 iroh 端点。各模型厂商的协议通过受控传输或 SDK 测试替身验证，测试过程中不会消耗付费模型额度。详细验证记录和未执行的外部核查项见[测试报告](docs/verification.md)。

重新打包源码：

```bash
.venv/bin/python scripts/sync_reference_templates.py --check
.venv/bin/python scripts/package_source.py --output cordate-v0.21.0.zip
```

打包使用严格的白名单，只包含源码、文档、品牌图片、配置案例和测试，不包含虚拟环境、运行数据库、邀请码、令牌或本地账户文件。

开发接口见[开发说明](docs/development.md)，模块边界见[架构说明](docs/architecture.md)。新增或适配科研配置前，请先阅读[科研案例适配规范](docs/profile-adaptation.md)和根目录的 [AGENTS.md](AGENTS.md)：优先用原生状态、角色和 Flow 表达科研流程，确有必要时再编写工具脚本。外部价格、模型能力、执行端协议和上游版本的维护入口，见[维护说明](docs/maintenance.md)和 `src/cordate/maintenance.toml`。

## 7. 文档导航

本 README 与 [README.en.md](README.en.md) 同步维护。`docs/` 下的大部分指南目前用简体中文撰写，其中 [external-tasks.md](docs/external-tasks.md)、[localization.md](docs/localization.md)、[task-center.md](docs/task-center.md) 和 [workflow.md](docs/workflow.md) 提供中英双语版本。

| 主题 | 文档 |
| --- | --- |
| 安装、模板与命令 | [命令行与项目创建](docs/cli.md) |
| 配置、角色、交接、Flow 与目录 | [配置入门](docs/configuration.md) |
| 工单、交接卡与值守规则 | [工作流：工单与交接卡](docs/workflow.md) |
| 扁平任务契约、阶段与优先级 | [配置入门](docs/configuration.md#用-tasks-写扁平任务契约)、[任务中心与资格派发](docs/task-center.md) |
| 材料接口与查询 | [状态接口](docs/state-api.md) |
| 权限、提案与留言板 | [权限说明](docs/permissions.md)、[材料内提案](docs/material-proposals.md) |
| 触发、执行与完成 | [任务与事件触发](docs/triggers.md)、[运行规则](docs/runtime.md)、[执行前准入](docs/execution-admission.md) |
| 任务中心与资格派发 | [任务中心与资格派发](docs/task-center.md) |
| 执行端与宿主接入 | [执行端](docs/executors.md)、[宿主 SDK 与 MCP](docs/host.md) |
| 外部任务与协作 | [外部任务接口](docs/external-tasks.md)、[网络协议](docs/network.md) |
| 工具与脚本 | [配置自带科研工具与脚本](docs/project-tools.md) |
| 架构与配置适配 | [总体架构](docs/architecture.md)、[适配规范](docs/profile-adaptation.md)、[参考配置](docs/reference-profiles.md) |
| 科研状态与上游核对 | [原生状态适配](docs/native-state-profiles.md)、[上游行为核对](docs/upstream-profile-fidelity.md)、[科研状态修补](docs/research-state-repairs.md)、[Worker 退出与下一轮](docs/worker-isolation-fix.md) |
| 开发、维护与验证 | [开发说明](docs/development.md)、[维护说明](docs/maintenance.md)、[价目维护说明](src/cordate/prices/维护说明.md)、[中英双语维护](docs/localization.md)、[验证记录](docs/verification.md) |

## 8. 许可证

Cordate 的原创部分采用 [MIT + No Capture License 1.1（MITNC-1.1）](LICENSE)，SPDX 标识为 `LicenseRef-MITNC-1.1`。这是一份源码可得的自定义许可证，不属于 OSI 认证的开源许可证：许可证向未被排除的主体授予 MIT 式的使用、修改、再分发和商业利用权利，同时依据第 2 条将实施不对称科研限制或设置不对称 VIP 门槛的 AI 实验室排除在外。随附的第三方源码、案例和资源，仍分别适用各自的许可证和署名声明。
