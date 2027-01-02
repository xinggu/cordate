# 可选执行端与认证

四类执行端作为独立发行包提供。安装核心不需要安装执行端；宿主模式不会导入它。独立运行通过同一 `prepare_execution / report_execution` 协议工作，不直接改状态数据库。

新课题可在「课题运行设置」直接为实例组选择执行端。同一角色可以添加多个本机实例组，每组单独选择运行参数。下拉框标注本机探测结果，安装与认证要求见下文各执行端说明。[在课题中选择执行端](configuration.md#在课题中选择执行端)

执行端对象按实际配置复用。同一配置的并发初始化只创建一个对象，其他执行端的初始化可独立进行。配置变更后，仍在预检、运行或等待原执行结果的对象继续保留，最后一个使用者退出且原执行已确认结束后进入关闭队列。后台同时关闭最多四个执行端，其他实例可以继续调度。节点关闭时会处理尚在初始化或预检的调用，并等待队列中的关闭操作结束。多个绑定取得同一执行端对象时，节点合并这些引用，只关闭一次。

清理时复用当前配置的静态绑定摘要。相对命令和凭证文件路径仍按当时的本地文件系统解析，改动链接目标后即可用新的绑定。

连续热更新时，同一执行器最多保留 16 个正在初始化、仍有引用或等待关闭的绑定版本。已缓存的绑定继续可用，其他执行器独立计数。额度满时，调度记录 `executor_cleanup_pending` 并沿用普通重试。旧绑定结束关闭后，调度可按最新配置继续派发。

节点一次最多移出 32 个对象交给后台关闭。若一次配置更新移除了更多绑定，驱动器保留这些对象并分批处理。队列满时，未缓存的新绑定等待普通重试，已缓存绑定及已启动轮次仍可继续。队列腾出位置后，调度继续处理本机待关闭对象和当前配置的轮次。

运行器定期检查正在运行的轮次时只查询其状态。结算或处理停止中的准入时，才读取完整执行记录。某一工作进程退出时，根据其原执行的确认状态清理对应绑定。已退出进程仍有待确认结果时，调度继续核对结案状态，保留恢复所需的执行端。

恢复轮询先核对本机轮次的状态和重试时间。到达重试时间后，调度只核对原响应编号或已确认退出的标记，实际恢复时读取原请求和回执。已结束轮次的临时回执按执行状态清理。

退出后的结算若已进入网络待发队列，协调轮询核对原操作和本机回执，由网络后台重送。后台重送期间，其他实例仍可准备或停止。

新轮次预检前，同批候选共用一次项目和预算检查。状态服务恢复就绪、项目允许启动且预算可用后，调度继续派发。已落盘回执的处理、原执行的恢复和停止控制仍按各自的就绪条件运行。正式准备和启动许可继续逐轮核对当前状态。

恢复原执行时，驱动器在异步预检返回后再读取该执行的状态。若已经收到确认退出的回执，恢复请求返回结算状态并跳过执行端重连。

## 并行会话与进程

同一节点使用相同执行端配置时，Codex 将并发轮次送入一个 App Server。每项执行分别持有 Codex 会话、轮次编号和获准工具。句柄中记录共享进程 PID 及当前执行、会话的标识。停止操作寻址到具体轮次。线程终局或宿主退出后才确认停止。单个轮次收到的公开输出、工具请求和用量只交给它自己的执行记录。执行端关闭时回收宿主。

Pi 在一个常驻 Node 进程内创建独立 SDK 会话。每个会话使用本实例的工作目录、私有历史、工具和取消信号。DeepSeek 通过官方 SDK 共用原生 Harness 进程。供应商、模型、思考档位、Goal 插件组合和历史存储位置兼容的执行可以共用宿主。每次执行独立建立 MCP 连接，并按会话绑定系统指令和工具凭据。最后一个执行结束时回收该 Harness 和已加载的原生会话。Claude Code 延用原生 CLI 的逐会话进程、登录和历史续接。

本机验收用两个独立任务向回环模型同时发起请求，核对进程 PID 相同、执行句柄与会话编号不同，停止一个任务后另一个正常交付。DeepSeek 另检查实际工具调用使用对应执行的 MCP 凭证。覆盖用例见 [多会话并行测试](../tests/test_shared_executors.py)。Claude Code 的原生进程模型见[官方说明](https://code.claude.com/docs/en/agent-view#the-supervisor-process)。

## 支持矩阵

| 路径 | 实现 | 原生 goal | 断线/重启后的原请求恢复 | 当前材料隔离 |
| --- | --- | --- | --- | --- |
| Codex App Server | 单轮新建、普通循环续接、flow 步骤续接、执行级动态工具 | 不声明 | 已退出的轮次可开始下一轮；未知执行按原 ID 处理 | 本机隔离协议与真实请求探测 |
| Claude Code CLI | print/stream-json、裸配置、仅指定 MCP、同实例续接 | 不声明 | 无可证明终局则保留 unknown | 按所核对的 bare/工具配置启用 |
| DeepSeek harness | 官方 Python SDK、最小插件组合、MCP、session 续接 | 支持真实原生 `/goal` 组合 | 无退出证据则保留 unknown；缺计量单独对账 | 禁用通用文件/shell插件，仅显式研究工具 |
| Pi SDK | 固定供应商与模型、实例私有会话、按轮授权工具、逐请求用量 | Pi Goal 扩展 | 同一进程可重放完整加密推理项。重启后可从已存会话开始新一轮，原执行结果未知时保留待核查 | 核对实际启用的工具名单 |

## 执行环境 `isolated` / `host`

`execution.environment` 省略时为 `isolated`。`host` 是显式的本机完全放开模式：运行端启用原生 shell、文件和网络能力，同时保留 Cordate 的 MCP 工具用于 `state.*` 等正式状态操作。只有声明 `host_environment` 能力的执行端才能启动 host 实例；节点还须在本机项目配置中设置 `deployment.allow_host_environment: true`，否则运行前返回 `host_environment_disabled`。`host` 下 Cordate 不再提供文件、网络或材料读取范围隔离，轮次、循环、预算和停止仍由运行器控制。

host 实例组还可通过 `deployment.shared_folders` 与实例组 `shared_folders` 获得显式的本机共享工作目录，用于软件开发、编译、测试与 Git 协作。运行器在启动前创建/核对目录，把逻辑名、绝对路径、读写模式与 `CORDATE_SHARED_<NAME>` 环境变量写入 host 提示词；支持按次执行环境变量的适配器同时注入进程环境。该授权是协作约定，不是沙箱边界；实例私有 workspace 继续存在，真正的权限隔离仍由操作系统用户、容器或挂载权限承担。配置方法见[配置入门](configuration.md#host-模式共享工作目录软件开发)。

| 执行端 | host 映射 |
| --- | --- |
| Codex App Server | 保留模型目录中的原生 shell、编辑和 code-mode 设置，并启用 `shell_tool`、`unified_exec`、`view_image`；线程使用 `sandbox: danger-full-access`、`approvalPolicy: never`，仍附带 Cordate 动态工具。isolated 与 host 使用独立进程缓存、模型目录与会话作用域。 |
| Claude Code CLI | `--tools default`、`--permission-mode bypassPermissions`；保留 `--bare`、`--strict-mcp-config` 和执行级 research MCP。若安装版本或组织策略禁止 bypass，原生工具仍可能被 CLI 拒绝。 |
| Pi SDK | 在 Cordate 自定义工具之外启用 Pi 内置 `read`、`bash`、`edit`、`write`、`grep`、`find`、`ls`；会话校验要求 Cordate 工具和 goal 的 `update_goal` 全部激活，并允许 SDK 额外激活原生的 `powershell`。isolated 仍严格只允许 Cordate 工具。 |
| DeepSeek Harness | 不再禁用 `tool-fs`、`tool-working-directory`、`persistent-bash`、`persistent-pwsh`，并把 `tool-fs` 的 `read`、`readImage`、`write`、`edit` 设为 `true`；仍保留 research MCP、goal 插件和提示词注入。host 与 isolated 使用不同的 Harness 宿主缓存，避免原生工具跨环境泄漏。 |

宿主注册的 `host_environment` 能力随普通能力刷新一并更新；已有桌面绑定需要重新刷新能力或重新绑定后才会获得该标记。

Danus 实机复验通过 DeepSeek Harness 与执行级 MCP 完成了研究、审查和结案。订阅 Codex 在原版 Danus 审查器中实际判定了同一份证明。Claude Code 的独立 CLI 冒烟测试读取用户配置后报告实际路由为 DeepSeek；隔离设置后未登录 Anthropic。细节见[验证报告](verification.md)。

当前真实适配器均不声明完整轮次的硬总 token 或执行时间保证。支持 `turn/steer` 的 Codex App Server 可向指定执行中的 turn 投递消息并核对回执。其他内置适配器目前支持下一轮交付。有限硬限额会被运行器明确拒绝。`max_output_tokens` 只控制供应商响应输出，不能当作含输入与多次工具循环的项目总预算。即时消息可由具备该能力的可信宿主通过 poll/ack 接入。

当前参考科研案例均使用普通轮次与统一 `state.*`，不再为复刻上游消息格式额外要求 `separate_system_prompt`、`conversation_messages` 或 `end_on_tool`。仍须满足工具、上下文隔离、所选模式和限额的真实能力检查。

同一 Codex App Server 适配器的并发预检共用当次 CLI 能力检测和模型目录读取。工具隔离按每个型号的目录条目分别核验。已开始的检查由适配器持有，关闭时等待检查退出。

统一执行规范的 `reasoning_effort` 覆盖适配器旧选项中的档位。Codex App Server 在进程配置、恢复线程和本轮请求上应用设置；Claude 使用 `--effort`，DeepSeek Harness 通过 SDK 初始化传入，Pi 按本机目录给出的型号档位预检，并在会话创建后复核生效的 thinking level。Codex 目录与 Claude CLI 可排除未支持的档位，其余模型的具体支持情况由供应商验证。

## 执行前模型准入

驱动器先调用 `preflight(model)`，得到可信能力和具体模型/来源绑定，再由 Runtime 取得共同执行授权。只有 starting 返回允许启动后才派发科研调用。没有从配置值补造“实际模型已验证”的默认能力，也不等待科研响应完成后才决定准入。

Pi 从本机已配置凭证的目录解析模型，供应商有歧义时应填写完整的 provider/model。CLI 与 Harness 在本机后端可用且所选型号显式固定后申请准入，不接受自动选模；这仍依赖可信本机软件，不能被描述成远端模型身份证明。

来源标识、共同 `allowed_sources` 和宿主方式见 [执行前准入](execution-admission.md)。模型目录存在不保证余额充足、调用永不失败或科研判断正确；实际后端错误继续由执行端处理，真实退出后按配置开启下一轮。

## Worker 退出与计量

DeepSeek Harness 将停止请求发送给对应会话，运行器等待该会话的原生终局。若停止发生在供应商返回完整计量之前，执行可按已确认停止结案，用量标记为未知。Danus 实测中，审查者和主控分别在写入任务及项目完成信号后走过这一路径。

执行端分别报告真实退出和业务结果。CLI 进程已经回收、或 API/Harness 已有可信终局时，即使用量缺失，也返回 `ended_confirmed: true` 与 `usage: null`；框架按配置推进下一轮，原预算预留继续等待对账。纯断线没有退出证据时仍保持原执行，避免重叠。已知业务失败也不再让框架关闭该实例，错误处理由执行端负责。

## 配置例子

### 在对话中配置执行环境

科研工作台插件的 `configure_environment` 支持 `check` 和 `setup`。传入项目标识时在该节点进程中运行，执行端有多个绑定时可指定 `binding`。Pi 安装使用已有版本锁和加载校验，随后用 Pi CLI 核验指定 provider 的账号并读取目录；需要 OAuth 时使用 `login` 在本机终端完成授权，再执行检查。指定型号时可单独做执行前预检。Codex、Claude Code 可复用本机 CLI；缺失时可在用户级框架目录安装官方 npm 包。DeepSeek Harness 使用框架锁定的 SDK 依赖和本机凭证。环境设置与课题默认型号分别保存。

### Pi 安装后配置

1. **在实际运行模型的节点安装。** 安装框架的 `cordate-executors` 包和 npm，并在启动节点的环境中运行 `node --version`。当前锁定 Pi Coding Agent SDK **1.5.2** 和 Goal 扩展 **1.0.11**，两者共同支持 Node.js **22.19.0 至 26.x 的正式版本**。在「运行设置 → 模型与实例 → 编辑默认值」选择 Pi，点击「安装 Pi 和 Goal 并读取模型」。首次运行也会自动安装同一套依赖。安装按节点的系统用户共用。[Pi 固定版本](https://www.npmjs.com/package/@earendil-works/pi-coding-agent/v/1.5.2) · [Goal 固定版本](https://www.npmjs.com/package/@kky42/pi-goal/v/1.0.11)
2. **检查本机账号。** 在启动节点的同一系统用户下运行下面的命令。返回 `ready` 就可以继续。使用 ChatGPT 订阅且尚未授权时，运行 `"$PI_BIN" auth login openai`，在浏览器完成 OAuth 后再检查。使用其他供应商时选择相应的 Pi 凭证或环境变量。Pi 默认保存账号配置在 `~/.pi/agent/`，设置 `PI_CODING_AGENT_DIR` 时以该目录为准。账号凭证保留在提供执行的节点。[Pi 认证说明](https://docs.pi.dev/latest/providers)
3. **绑定模型与思考档位。** 回到同一设置页点「刷新目录」，选择实际列出的完整 `provider/model` 并保存。此次 OAuth 长推理实测使用 `openai/gpt-6.2-sol`、`max`。角色、实例组或 Flow 步骤如果覆盖默认值，也要核对该处的绑定。共同配置使用来源白名单时，OpenAI 这一绑定对应 `pi:openai`。已有账号可直接读取本机模型目录，本次实测无需自建 `models.json`。
4. **按任务选择 Goal。** 需要持续攻关时，将角色的 `execution.mode` 或对应 Flow 步骤的 `mode` 设为 `goal`。工作进程会加载已安装的扩展，自动提交 `/goal` 和题面，并核对 `update_goal` 的完成回执。普通单轮使用 `single_round`。安装扩展后，运行器按每个任务选定的模式启动。[Goal 扩展](https://github.com/kky42/pi-goal)
5. **确认断流恢复范围。** 单轮和 Goal 都会自动重试符合条件的 Responses 断流，重发原输入时附回该进程已收到的完整加密推理项。无需另装 Durable 或填写重试配置。Goal 可以让任务继续攻关。两种模式的重试项都只保留到当前工作进程退出。节点重启后，可用已保存的会话开启新一轮。本项目尚未集成 Xean 从 SQLite 恢复同一次提交的能力。[同进程断流与 Sol 6.2 实测](#pi-的断流重试) · [Xean 跨进程恢复对照](#xean-pi-durable-与进程重启)

**检查与修复。** 安装完成后，同一位置提供「检查并修复 Pi 安装」。工作台在临时账号目录中离线加载锁定版本的 SDK、HTTP 客户端、模型库和 Goal 扩展，并检查 `/goal` 命令和 `update_goal` 工具是否注册。检查通过就复用原安装。账号是否可用、能选哪些模型，仍用上一步的认证检查和模型目录核对。

同一系统用户的多个节点使用同一个框架数据目录时，共用按 Pi 和 Goal 版本区分的安装锁。npm 下载到本次安装专用的临时目录。连续 180 秒没有安装输出才触发下载空闲超时，持续报告进展的大包可以超过三分钟。安装进程退出后，尚在自己临时目录中工作的 npm 子进程不会占用其他节点的安装锁。

npm 成功退出、锁定包版本和入口文件核对通过后，安装器把整份下载移至同级 `.pi-1.5.2-goal-1.0.11.ready`，随后离线加载 SDK 和 Goal。如果此时加载检查超时、进程中断或启用步骤中断，普通启动也会处理这份候选。现存安装通过加载检查时，节点继续使用它。如果现存安装缺失或无法加载，节点重新校验候选，通过后直接启用。若此前 npm 尚未成功退出并交接完整目录，下一次仍要重新运行安装。加载检查明确判定新包无效时，旧运行目录继续保留。成功修复后，旧目录保存在 `pi-1.5.2-goal-1.0.11.previous-*/runtime`，具体位置见本机日志。Pi 账号和研究会话保存在各自的目录。

macOS / Linux 可直接使用框架安装的 CLI。在节点用户的终端中检查凭证和目录即可，不会发起数学推理请求。

```sh
PI_BIN="${XDG_DATA_HOME:-$HOME/.local/share}/cordate/executors/pi-1.5.2-goal-1.0.11/node_modules/.bin/pi"
"$PI_BIN" auth check --provider openai
"$PI_BIN" --list-models gpt-6.2-sol
```

`agents.yaml` 中的默认绑定示例，适用于本机目录确实列出该型号与档位的节点：

```yaml
executors:
  pi:
    kind: pi
deployment:
  defaults:
    executor: pi
    model: openai/gpt-6.2-sol
    reasoning_effort: max
```

**需要代理时**，为启动节点的进程设置实际可用的 `HTTPS_PROXY` / `HTTP_PROXY`，或在 Pi 的用户级 `settings.json` 中配置 `httpProxy`。已有进程代理变量优先。可选的 `httpIdleTimeoutMs` 控制 HTTP 响应头和流的空闲超时，它衡量等待网络数据的空闲时间。一轮数学推理可以持续更久。网络直连正常时可以保留默认设置。框架会自动应用这些网络设置。[Pi 网络设置](https://docs.pi.dev/latest/settings)

同一执行端同时启动多个实例时，共享本次 Pi 模型目录探测，后续一批会重新读取。完整 `provider/model` 优先匹配指定供应商；只写型号时需要唯一匹配。工作进程沿用 Pi CLI 的 HTTP 代理和网络空闲超时，使用同一套 HTTP 客户端与连接配置。实际研究会话仍只加载本轮允许的工具和扩展。

Pi 在完成会话、模型和工具核对之后等待运行器最后确认。确认之前停止或无法打开所需的旧会话时，供应商请求数为零。派发之后，已收到的逐次用量照常登记。供应商省略计量、SDK 返回无法区分来源的全零用量、或中断而没有终局时，整轮总量留待对账。SDK 会话已退出的取消可以确认执行结束，并保留尚待核对的用量。

#### Pi 的断流重试

**安装后自动生效。** 项目自带的 `pi_retry.mjs` 由 Pi 工作进程加载，单轮和 Goal 都使用这段逻辑。用户无需安装 Durable 扩展，也无需在 `agents.yaml` 或 Pi 的 `settings.json` 添加 `retryContent`。

Pi 首次请求使用运行器的启动许可。无论使用哪种模型协议，后续模型请求都会重新检查执行状态，包括服务报错后重试、工具结果返回、Goal 继续和自动上下文压缩。SDK 在同一次调用中通过 HTTP 请求接口再次 POST 时，也会经过检查。压缩产生的用量按供应商请求单独登记，摘要保留在本实例的私有会话中。停止条件生效时，工作进程结束，已收到的有效用量仍可查看。

对使用 Responses 协议的无状态 HTTP JSON 请求，执行端将当前请求与原请求比较，包括实际地址、请求头（含身份凭证）、完整输入、工具和模型参数。完全匹配时，执行端可将失败尝试中已完成的 `reasoning` 项附到 `input` 末尾。执行端只从供应商发出的 `response.output_item.done` 事件提取这些项。每项须有 ID、非空 `encrypted_content` 和格式有效的 `summary`，并能对应本次提供方响应。连续重试按项 ID 去重。同一轮 SDK 调用中若重新 POST 或收到不同响应编号，只有与最终失败响应对应的完整项才能成为本次新增的重放内容。普通失败正文、未完成推理和工具草稿不会加入重试输入。

凭证刷新、模型变化或请求正文变化会清除上次请求的复用资格。已重定向响应中的推理项不参与复用，携带复用项的重试也禁止跟随 HTTP 重定向。WebSocket 续接、已引用上个响应的请求以及其他非适用传输保留 SDK 自身行为。临时复用状态随本次执行退出而释放；用已有 JSONL 会话开启新轮次时，仍按原有会话和读权限规则加载历史。失败尝试缺少终局计量时，总用量继续留待对账，加密项数量不能换算为节省的 token。[OpenAI 推理项说明](https://developers.openai.com/api/docs/guides/reasoning) · [Pi SDK](https://docs.pi.dev/latest/sdk)

**无工具推理能持续多久？** Xean 作者记录的约 15 分钟断流发生在 Pi 配合 CLI 代理的实验中。本机 Codex App Server 对照使用 Sol 6.2、`max` 和 `single_round`，关闭内置能力，提供空工具清单。提示词要求先独立推导、检查反例，再给出证明。在三维 Dirichlet 题上，轮次持续 22 分 22.84 秒后中止，末次采样为零工具、无公开答案。另一道铺砌题在 11 分 57 秒交付了回答。前一个时长记录的是本地轮次，底层连接是否全程保持同一条仍未知。Codex 的 SSE 空闲超时按网络事件间隔计时。[Xean 实测问题记录](https://github.com/chaoxu/xean/issues/24) · [OpenAI 配置参考](https://learn.chatgpt.com/docs/config-file/config-reference)

工作台会在连接仍打开时分批显示已收到的公开正文。启用会话记录时，同轮每次模型尝试的公开消息各自保存，消息结束时按供应商的最终正文原位校正。重试成功后，本轮返回最后一次的终稿。 如果最后一项公开内容与终稿一致，直接沿用该项。如果终稿只与较早一次尝试相同，而后面已有不同草稿，会话末尾会保存确认的终稿。收到正文后取消或异常退出时，可查看此前已经送达的片段。推理项和工具草稿不会显示在公开正文里。每次请求已收到的有效用量单独登记，任一次请求缺少终局计量时，整轮总量仍为未知。

##### Xean Pi Durable 与进程重启

| 场景 | 可以接续的内容 |
| --- | --- |
| 本项目的 Pi 工作进程存活，符合条件的模型流中断 | SDK 重新 POST 原输入，框架把本次已完成的加密推理项去重后附回。模型尚未完成的思路没有可重放的完整项。 |
| 本项目的工作进程退出或节点重启 | 已有 JSONL 会话可按原实例权限开启新一轮。回环测试中，停止后换新进程打开原会话，新请求包含此前已完成的问答、被打断的追问和新的续写指令。上一进程为重试保留的加密项已经释放。原执行尚无退出证据时，运行器保留 `unknown` 和原预算。 |
| Xean 4.5.0，断流错误已写盘，进程在等待重试时退出 | 新进程从 SQLite 打开同一次提交。固定版本用 `retryContent: "completed-reasoning"` 重组输入。测试中重发了原题和 1 个 ID、密文均相同的完整推理项，公开草稿留在诊断历史。 |
| Xean 4.5.0，流仍打开时进程被强制终止 | 新进程把被打断的消息标为 `aborted`，从原题再发请求。测试中虽已确认 SQLite 写入了完整推理项，恢复请求仍带回 0 项。 |

Xean 角色使用打过补丁的 Pi Durable 1.5.0。补丁从标为 `error` 的失败消息中选择与 API、供应商、模型匹配的完整加密推理项。达到输出长度上限时，角色另有续写提示。数学笔记由 Xean 单独保存。[角色策略](https://github.com/chaoxu/xean/blob/26669ebb071f8fc13e8a51f66a474d7ce9af387a/src/role-runtime.ts#L44-L52) · [推理项筛选补丁](https://github.com/chaoxu/xean/blob/26669ebb071f8fc13e8a51f66a474d7ce9af387a/patches/%40earendil-works%252Fpi-durable%401.5.0.patch#L137-L165)

**此前已经答完的题会保留吗？** 两组 Xean 回环测试都先完成一轮问答，确认“前 n 个正奇数的和是 n²”，再在追问 n = 12 时中断。新进程发送的请求里，上一轮的提问、完整回答和当前追问都按原顺序保留。两种中断时机影响的是当前尝试能带回几个完整推理项。此次使用真实 Durable 调度器、SQLite 和 HTTP 客户端，关闭了上下文压缩。题目、密文和服务回答均为测试数据。

复现时在固定提交 `26669ebb` 的 Xean 检出目录运行 `bun install --frozen-lockfile`，再从框架源码目录运行 `bun scripts/verify_xean_durable.mjs /path/to/xean`。每组启动两个工作进程，所有模型请求均发往本机回环服务。[跨进程复核脚本](../scripts/verify_xean_durable.mjs)

**如何判断重新 POST 后还保留了什么？** 看新请求的 `input` 能核对本次发出的题面、历史问答和加密推理项。对推理项可在本机比较 ID 和密文，只记录匹配数量。如果断流早于第一个完整推理项，这次尝试可带回的新增推理项就是零。`input_tokens_details.cached_tokens` 则记录供应商命中的输入缓存。即使缓存命中为零，请求中仍可带有完整历史和推理项。[OpenAI 会话状态](https://developers.openai.com/api/docs/guides/conversation-state) · [OpenAI 提示缓存](https://developers.openai.com/api/docs/guides/prompt-caching)

**线上实测。** 2026 年 11 月 19 日，以本机 ChatGPT OAuth、`gpt-6.2-sol`、`max` 和零工具求解三维 Dirichlet 径向子题。收到第一个完整推理项后主动截断流。**2.024 秒后**，本项目 Pi 重新 POST，观测到与原项相同的 ID 和密文。服务完成该请求并返回了数学终稿。第二次请求报告缓存命中 **0 token**。第一次缺少终局用量，整轮成本和节省的推理量均未知。本次受控测试验证同一进程的重试，进程重启的范围见上表。

此前，普通 Pi 的一个真实 OAuth 样本在约 903 秒时自然断流，原版 SDK 的下一次 POST 没有带回推理项。修复后的框架在本机回环服务连续两次断流后，两次重试分别带回 **1 项、2 项**。将真实失败记录交给 Xean 固定版本的补丁在本地编码，同模型两个样本分别带回 **45 项、27 项**，换模型均为 0。

在已安装框架及执行端包的源码环境运行 `python scripts/verify_pi.py`，可用临时目录和回环模型复核工具、Goal 完成与受阻、会话续接、重复断流及停止重试。断流用例检查连接关闭前能否收到公开片段、各次尝试的正文与用量以及下一次请求的输入。超过 8 MiB 的终稿用例检查完整交付，长上下文用例检查自动压缩前的停止控制和用量登记。完整节点用例在起草步骤注入两次断流，执行独立复核后重新打开节点，再分别续接起草和复核步骤。它同时核对 Pi 收到的会话输入和工作台保存的公开消息归属。脚本通过 npm 安装锁定依赖，模型请求只发往本地测试服务。

在同一台 Mac 上使用命令行和桌面应用随附的 Codex 时，两者版本与目录可能不同。可用所选可执行程序的 `debug models` 命令核对精确型号和思考档位，再将能提供该型号的实际可执行文件路径填入本机 Codex 执行端设置。测试对照时应记录双方版本和实际绑定的型号。

旧课题可继续打开。在「课题运行设置」把默认执行端改为 Pi，核对角色、实例组和 Flow 步骤的显式绑定，再选择可用模型。若角色使用来源白名单，请由共同配置发布者确认新的 `pi:<provider>` 来源。原自定义 Responses 配置的服务地址和私有凭证需要在 Pi 本机重新配置。已有响应编号的历史执行可以按原绑定恢复，新的轮次需要迁移。

Claude：

```yaml
executors:
  claude:
    kind: claude
```

当前桥要求 Claude Code `2.1.268+`，使用 `--bare --tools "" --strict-mcp-config` 等隔离参数。需要按安装版本的 bare 模式配置认证；普通交互模式使用的订阅登录或模型路由可能在 bare 模式不可用。以此次本机 `2.1.231` 的帮助为例，bare 跳过 OAuth 和钥匙串。升级后应重新验证隔离参数与实际模型。

Codex：

```yaml
executors:
  codex:
    kind: codex
```

Codex 在取得准入后获取共享宿主，在线程创建或恢复并报告开始后、发送模型请求前再次检查调度授权。未派发的停止记录为零用量。中断已派发请求且缺少完整计量时保留待对账用量。

`options.protocol: app_server` 在 stdio 上执行单轮，预检核对所选模型、隔离协议和实际发送的工具列表。如果当前 Codex 的目录未列出所选模型，工作台在实例上显示「启动受阻」和原因。同一台 Mac 可以同时安装命令行版和桌面版 Codex，它们提供的模型目录可能不同。在「运行设置 → 节点设置 → 已配置的执行端」编辑 Codex，填写已经核对过的可执行程序路径，或在「模型与实例」选择该执行端提供的型号。

临时线程随运行结束解除订阅。需要续接时，Codex 保存线程历史，适配器在实例私有目录登记授权绑定和历史位置。恢复时核对实例、身份、模型和工具描述。旧版线程在原实例私有宿主目录中恢复，沿用原生索引和历史。新任务默认使用共享宿主目录。续接后仍使用当前轮次的材料范围和角色指令。

Codex App Server 执行端通过当前 OpenAI 提供方的模型目录核对指定标识。账户可见型号可能晚于 CLI 自带的静态目录发布。每个型号仍要通过工具隔离预检，线程启动时核对实际返回的模型和提供方。

Codex 用恢复时回放的上轮累计用量作为基数，按当前 turn 的累计增量报告本次 execution 的 tokens 和实际经过时间。缺少完整计量时进入待对账状态。Claude Code 通过 stream-json 输入带 UUID 的用户消息，使首轮任务和回答都可随 `--resume` 恢复，用量取自本次 CLI 的 result 事件，DeepSeek Harness 使用 `resume_session` 与本轮 SDK 事件。详见 [App Server 协议](https://developers.openai.com/codex/app-server)。

传统 `exec` 模式保留命令构造与事件解析，但 `context_isolation=false`。核对当前 Codex 源码发现：关闭 shell 等 feature 不会完整移除 `apply_patch` 与可能的 additional tools；严格 ToolPolicy 属于内部扩展接口，当前 exec CLI 没有公开对应完整允许名单。核心要求所有执行兑现隔离，因此会拒绝启动。不能靠 `--unbounded`、只读 sandbox 或一个提示词解除这个限制。将来可用正式公开的完整工具策略接口实现适配后再修改能力声明。

依据：[Codex tool specification](https://github.com/openai/codex/blob/main/codex-rs/core/src/tools/spec_plan.rs)、[ToolPolicy](https://github.com/openai/codex/blob/main/codex-rs/ext/extension-api/src/tool_policy.rs)。

DeepSeek：

```yaml
executors:
  deepseek:
    kind: deepseek_harness
```

安装 `python -m pip install -e './executors[deepseek]'`；额外依赖锁定 `deepseek-harness-sdk==0.2.1rc2`，其运行时依赖提供对应的原生二进制。默认读取 `DEEPSEEK_API_KEY`；需要其它位置时配置凭证变量或兼容 `dsh` 路径。此次已安装该 SDK 与同版本 runtime-bin，实际验证了原生 goal 组件启动、session 创建，以及 MCP 客户端对本机服务的初始化/工具发现；没有调用模型，不等同于真实账号 goal 任务闭环已通过。SDK 桥使用最小配置加显式 goal/MCP 插件，模型 token 统计含输入、输出、缓存及压缩等 SDK 明确报告的用量；遇到缺少用量的尝试不会以零结算。官方项目是快速变化的开发预览，所安装 SDK/二进制需要与此协议核对。[官方仓库](https://github.com/deepseek-ai/deepseek-harness)。

## 模型用量与官方 API 折算

工作台「执行实例 → 运行详情 → 按模型查看用量与费用」按需读取本课题、本节点回执，区分执行轮数和已确认的 API 请求次数；查看其它节点时切换工作台。也可使用 `cordate usage-cost 项目目录` 导出 JSON；`--deepseek-currency USD` 选择官方美元价，默认选人民币。不同币种不相加。

模型、执行来源、首次回执时间、数量、计价版本和区间存在节点本地，明细不保存提示词。普通输入、缓存命中、缓存写入和输出分开计费。 桌面宿主和独立 Codex 执行端均可记录后端给出的请求分项；累计通知包含多个请求时保留其合计数。缺少单次请求明细的旧执行只按观察数量给出可证区间，未知型号或服务档位不定价。参考价不是账户实际付款。价目来源、更新会话输入和定时触发设计见[维护说明](../src/cordate/prices/维护说明.md)。

请求的已知时间区间跨过调价日时，估价覆盖区间内每个适用版本，并保留涉及的价目日期。缺少区间起点的价目，或有版本未收录该币种和型号时，该币种显示待定价。


Pi 原生 Goal 会话先将本轮完整研究输入放入该会话，再启动目标。原生目标的长度限制只作用于目标描述；目录、字段说明及科研输入完整交付。参见[会话提示词与实测样例](runtime.md#新建与续接会话的提示词)。


## 提示词和工具的实际传输方式

以下为本机受控模型接收端抓到的 Pharos 审核样例。执行规范统一提供完整应用指令和用户任务，原生客户端保留各自的默认指令与历史编码方式。

| 执行端 | 本轮应用指令 | 任务与续接 | 该样例的工具 |
| --- | --- | --- | --- |
| Pi | 资源加载器的 `systemPrompt`；测试推理模型编码为 `messages[0].role=developer`，其他提供方可映射为 system | `session.prompt` 用户消息；续接回放原对话 | `tools` 中 9 个函数 |
| Codex App Server | 每次 `turn/start` 的 `collaborationMode.settings.developer_instructions` 成为 Responses `input` 内的 developer 消息，外层还有原生 `instructions` | 用户文本经 `turn/start.input` 传入，`thread/resume` 恢复历史；规则变化会追加当前轮的 developer 说明 | 独立注册 `dynamicTools`，本地 Responses 请求有 9 个工具 |
| Claude Code | CLI 的 `--append-system-prompt-file`，在 Messages 请求的顶层 `system` 中与原生系统提示词一起传递 | stream-json stdin 的 user 消息，`--resume` 恢复会话 | 经执行级 MCP 提供，本次 9 个工具 |
| DeepSeek Harness | 可信 Cordis 插件注册字面系统指令段；测试 SDK 的模型请求采用 Messages 格式，使用顶层 `system` | 普通轮走 `Session.run`；原生 Goal 命令另附用户层任务上下文；SDK 恢复会话 | 本次 9 个研究工具和 3 个 MCP 资源工具 |

Codex 样例使用真实 App Server、本地测试提供方和运行器生成的审核指令、用户输入及工具定义。其余样例使用运行器、对应适配器与本地兼容接口。实录不含传输层鉴权头。请求中的模型标识对应测试绑定，无供应商推理费用。
