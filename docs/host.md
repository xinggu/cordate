# 宿主控制与 MCP 插件形态

## 去掉执行端后保留什么

安装 `cordate-core[web,host]`，不安装 `cordate-executors`，令 `deployment.execution_source: host`。配置、角色/实例、flow、权限、资源、状态、工具、网页都保留。分布式参与时额外装 network 依赖。配置中的 executor 被忽略；科研执行开始前，可信宿主登记的具体模型和来源仍须符合实例配置与共同角色政策。

本节点各组共同使用的模型可以在 `deployment.defaults.model` 声明一次，特殊组再覆盖。宿主身份、能力和生命周期由可信连接层提供，不能靠省略 YAML 推测；默认配置及网络接入入口见 [配置入门](configuration.md)。

MCP 只承载模型工具。可信 controller 才负责实际启动 session、取得后端统计和报告生命周期，模型不能用工具伪造自己的消耗或已完成状态。

常驻数量、任务调度（`dedicated`/`assigned`/`claimed`）与未迁移模板的共同触发机制在宿主形态下继续由同一运行器处理。controller 承接已有实例并调用 prepare，不重新扫描全表、计算全网副本数或自行生成一套触发实例。准备好的执行规范只附当前绑定任务或来源的权限投影，仍须取得启动许可。配置见 [task-center.md](task-center.md) 与 [triggers.md](triggers.md)。

## 三类凭证

可信 controller 可在执行期间按请求补充费用明细：`await execution.model_usage(request_id, tokens, at=timestamp, price_source=source)`。时间须含时区；`tokens` 至少有 `total`，可增加 `input`（含缓存）、`output`、`cached`、`written` 和按时长拆分的 `writes`。仅从后端回执取数；报告重复请求时保持相同 ID。可选 `price_source` 必须是已核实的官方路由（例如 `responses:https://api.openai.com/v1`），不能据模型自述填入；不报告时未知宿主保留用量、费用待定。该接口只记录分项，不替代累计 `usage` 与终局报告。

桌面插件会将 Codex 执行端报告的请求分项交给节点。若后端一次通知合并了多个请求，宿主传入 `single=False`，网页将保留总量，将请求数标为部分已知。重复收到同一请求的明细使用同一请求标识。同一执行的宿主报告按序发送，流式输出和请求计量在传输失败时可用原序号、原内容重试。节点将序号和相应的数据一并提交，再次收到已确认报告时保留原结果。

| 凭证 | 使用者 | 可以调用 |
| --- | --- | --- |
| operator | 本节点管理员 / 工作台 | 配置、节点、实例、宿主登记、材料管理 |
| host | 可信软件连接层 | 准备执行、报告真实生命周期/用量、恢复原执行、即时消息确认 |
| execution | 当前模型工具桥 | 仅绑定当前实例和轮次的工具 |

宿主轮换 token 保留 host ID 和最近登记的能力，便于恢复。轮换在同一事务内注销旧 host token，清除该宿主的执行凭据及以这些凭据打开的 MCP 会话，并签发新的 host token。新凭据可接管原执行。撤销宿主执行同一凭据清理并请求对应实例停止。升级后首次启动也会清理历史撤销执行凭据及其关联会话。节点在签发工具访问凭据前重新确认现行宿主凭据与执行归属，并核对执行仍可接管。凭证应通过文件或受保护环境传给连接程序，不能拼入模型提示词。公网管理连接须由用户配置 HTTPS。SDK 仅允许 HTTPS 或 loopback HTTP。

工作台从有效宿主登记读取实际模型与思考档位，按固定宿主标识排列。同一模型有多条有效登记时使用它们共同支持的档位。模型目录缓存使用这组字段，凭据轮换或即时消息能力变化时可以复用原目录。

## 登记宿主

操作员向 `POST /api/hosts` 提交真实能力，例如：

```json
{
  "name": "my-trusted-controller",
  "model": "YOUR_MODEL_ID",
  "capabilities": {
    "models": ["YOUR_MODEL_ID"],
    "native_goal": false,
    "resume_session": true,
    "context_isolation": true,
    "host_environment": false,
    "tools": true,
    "usage_tokens": true,
    "usage_time": true,
    "hard_token_limit": false,
    "hard_time_limit": false,
    "auto_start": true,
    "instant_message": false,
    "stream_recovery": false,
    "end_on_tool": false,
    "separate_system_prompt": true,
    "conversation_messages": false
  }
}
```

返回的 `token` 交给 controller。能力值来自后端文档、固定路由和可信预检，不能依靠模型自我声明。登记时服务端绑定 `model_admission={model, source: "host:<name>", selection: "registered_host"}`；prepare/recover 使用这份登记，不接受模型或调用请求临时提供另一个型号。错误的能力声明会破坏预算/权限保证，所以通用桌面 MCP 客户端不能直接照抄 `true`。

新执行需要 `separate_system_prompt: true`。宿主将 `system_prompt` 作为本轮完整的 developer/system 指令，并把 `prompt` 或有序的 `input_messages` 作为任务输入，工具单独提供。续接也需应用当前指令。按需声明的其它能力包括：`end_on_tool` 在带有 `ends_round: true` 的工具首次成功提交后结束本轮，失败提交仍由同一 worker 处理。两项只接受布尔值，未实现时保持 false。确需原多消息协议的其它配置按实际需求另行检查，不能仅为了通过检查而声明能力。

`host_environment: true` 表示该受信宿主能在 `execution.environment: host` 下提供运行端原生 shell、文件和网络工具；它仍需节点本机开启 `deployment.allow_host_environment`，且不能替代 `context_isolation`、工具授权或其他正常能力。桌面绑定升级后可用原绑定命令加 `--refresh-capabilities` 更新此标记。


每次 `prepare` 必须先完成共同执行准入，拿到 `launch_allowed` 才启动真实后端；资格不符时没有科研调用。受信宿主登记是执行前的路由约定，不是模型供应商证明，详细规则见 [执行前准入](execution-admission.md)。

支持 `reasoning_effort` 的宿主按执行规范的同名字段设置当轮思考程度。可在能力登记中附 `reasoning_efforts` 列出绑定模型支持的档位；旧宿主需要重新预检并刷新登记后才能承接显式指定程度的执行。

## Python SDK 的真实接法

`await host.instances()` 可查看包括历史实例在内的完整列表。宿主调度循环可用 `await host.instances(include_history=False)` 获取调度所需的实例，包括常驻槽位、仍有当前执行或待释放任务的实例。对应接口为 `GET /api/host/instances?include_history=false`。

桌面控制器用 `dispatch_candidates=true` 请求空闲实例和可继续准备的本宿主轮次。节点只返回实例编号、角色、状态、常驻槽位、触发绑定、`claim_candidate` 标记和当前执行编号。候选查询也会识别未绑定任务的 `claim_candidate` 认领工作实例（由可认领的 `max_concurrent` 组按需创建），确保它们能被实际调度并在首轮调用 `task.available` / `task.claim`。项目暂停、节点未就绪或本方案未承接执行时返回空列表。按指定输入执行时，候选须同时匹配任务引用和角色。候选仍须通过预检、`prepare` 和启动许可。配对较早版本的节点时，控制器可以接收完整列表，并在模型预检前查询原轮次状态。

以下是连接层代码轮廓，`backend` 代表你实际使用的软件 SDK，不是框架自带的另一个模型：

```python
import asyncio
from cordate.host import HostClient

async def execute_one(url, host_token, instance_id, backend):
    async with HostClient(url, host_token) as host:
        execution = await host.prepare(instance_id)
        if not await execution.claim_start():
            return  # 没有获得一次真实启动的授权，不再启动请求
        try:
            session = await backend.start(
                prompt=execution.spec["prompt"],
                system_prompt=execution.spec.get("system_prompt"),
                model=execution.spec["model"],
                session=execution.spec["session"],
                mcp_url=execution.mcp_url,
                mcp_token=execution.token,
            )
            await execution.started(session.handle, session.session_id)
            monitor = asyncio.create_task(execution.watch_control(
                lambda reason: session.cancel(reason=reason)
            ))
            try:
                result = await session.wait_finished()
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
            await execution.finish(
                tokens=result.measured_total_tokens,
                execution_seconds=result.measured_execution_seconds,
                output=result.output,
                session_id=result.session_id,
            )
        except Exception as error:
            await execution.unknown(type(error).__name__)
            raise
```

桌面控制器按执行端回执区分两种停止结果。执行端能确认已退出时，控制器保留该回执中的用量、会话和未启动原因。控制器协程被取消且缺少执行端回执时，节点记录 `unknown`，保留原轮次和预算预留。用 HTTP 直接报告退出时，`ended_confirmed` 接受 JSON 布尔值。

绑定节点的桌面调度器使用同一个 Codex 执行端并行处理各实例，手动领取和自动派发都进入这个调度器。每个执行单独监控停止、消息和最终回执。手动请求经本机私有 Unix 套接字提交。

桌面宿主取得退出回执后，先在已绑定节点的私有目录 `desktop-pending/<执行 ID>.json` 原子保存，再向节点提交。文件包含最终输出、会话、用量，以及尚待确认的一条前序报告（如有）。请求没有送达或回包丢失时，常驻控制器会用原宿主身份、原地址、原序号和相同正文重发。节点确认终局后，控制器将本轮结果归档到 `desktop-work/<执行 ID>/receipt.json`。研究输出与用量沿用既有归档字段。如存在曾待确认的前序报告，私有归档另保存它的原文。若本地写盘失败，控制器仍会尝试直接向节点报告。

同一执行已有待送回执时，内容不同的新回执会被拒绝，原文件保留。项目暂停期间也可补报结果。补报每次最多同时处理四份待送回执，逐项遍历待送目录。每个补报结束后，该位置立即处理下一份文件。查看执行状态时，`await host.execution_status(execution_id)` 仅读取归属本宿主的执行编号、状态和模型。轮询不创建工具凭证。已结束执行的 `recover` 仍可用于补账，响应的 `execution_token` 为 `null`。

调度器在退避期内保留失败实例的重试状态。实例已离开候选且退避结束后，下一次成功轮询会清理对应的临时诊断。

`watch_control` 在暂停、完成、撤权、断线或控制连接丢失时请求真实后端停止；默认每0.5秒检查、单次5秒超时。宿主必须实际实现取消并确认原 worker 已退出，不能把取消请求视为已经结束。真实退出可先用 `await execution.finish(reason="failed")` 报告，即使用量暂缺也会推进配置轮次；缺失用量保留原预算预留。之后取得完整计量时，再对同一个 execution 调用 `finish(tokens=..., execution_seconds=..., reason=...)` 补账，不会再次推进轮次。无需给模型提供控制凭证。

实际挂起原 worker 后，宿主可调用 `await execution.report("usage", paused=True)`。恢复同一 worker 后调用 `await execution.report("usage", paused=False)`。如果已有累计用量，可在同一报告中一并提交。暂停期间节点拒绝新的执行检查，暂停秒数不占单轮限时。

未知启动/报告不能作为启动一个新 session 的理由；应 `await host.recover(execution_id)` 并查询原后端句柄。恢复后的报告沿用原序号和所有权。SDK 会保留尚未成功回报的报告正文，要求原样重试。

## MCP 入口

`/mcp` 为执行级 Streamable HTTP，支持初始化、tools/list、tools/call 与会话关闭；响应使用 JSON，不建立额外的全量会话正文管理服务。其兼容性通过官方 Python MCP ClientSession 实际测试。

MCP、HTTP 和本地驱动调用工具时共用执行状态与实例权限的字段投影。内存中已有工具绑定时，普通调用不会把完整研究提示词读入 Python。进程重启后仍须核对原配置版本才能重建工具绑定。

模型侧工具名把第一个 `.` 转为 `__`，例如 `state.query` → `state__query`。HTTP 直接工具入口使用原始名称：

```text
POST /api/execution/tools/state.query
Authorization: Bearer <execution-token>
X-Tool-Call-Id: <供应商给出的稳定调用ID>
```

支持 stdio MCP 的客户端可配置命令：

```bash
python -m cordate mcp-proxy --url http://127.0.0.1:8765/mcp --token-file /absolute/path/execution.token
```

这里必须是 execution token，不能是操作员或 host token。这个代理不提供准备/结束执行工具，也不主动开下一轮。

MCP 去重身份包含 MCP session ID 和 JSON-RPC request ID，保证同一 transport session 内重传。新建 MCP session 后不要自动重发此前结果不明的写入；应通过可信连接层检查原调用证据。HTTP 工具入口的稳定 `X-Tool-Call-Id` 可跨传输重连保持同一原调用身份。

## 用户消息

消息先写入共享 `user_messages` list，再交付。

- **下一轮。** 运行器从已确认的有效记录中选择发给本节点、本实例且尚未投递的消息，按本机登记原始发送操作的顺序放入执行规范。节点时间回拨也保留这个顺序。离线草稿等到正式确认才可投递。后端报告 `started` 后才登记投递结果。正文不可读时消息继续保留。角色仅可读正文和投递目标时，提示词里只出现正文。
- **即时。** 桌面 Codex 适配器预检 `turn/steer` 后可登记 `instant_message`。节点在登记原始消息时一并绑定目标执行。宿主用 `await execution.messages()` 按登记顺序获取这轮已确认、仍有效且可读的正文，注入后调用 `await execution.acknowledge_message(message_id)`。相同消息的重复确认返回首次保存的结果。桌面控制器遇到注入结果不明时确认 `delivery_unknown`。确认响应丢失时，同一控制器只重试确认。
- 后端不支持即时投递时，只有用户明确选择“允许延后”才转成下一轮；否则明确拒绝。

调用 `POST /api/messages` 时，可以在 `X-Operation-ID` 请求头传入稳定的操作编号，例如 `message_001`。连接中断后以原编号、原正文和相同目标重试。返回值包括材料回执和 `delivery`，即时模式还包括原 `execution_id`。同一编号的成功重试保留首次投递结果，已延后的消息仍按下一轮处理。另一条指令使用新的编号。工作台在当前页面对未获回执的同一份草稿沿用原编号和目标轮次。

本机执行端返回 `waiting_for_commit` 表示仍在等材料回执。原操作随后获得正式确认时，节点会自行尝试投递。配置允许离线追加的材料可以在重连后走这条路径。原轮次暂停时保留消息等待恢复，接口返回 `waiting_for_target`。确认前原轮次已经结束，或正文在投递前已撤回时，结果为 `not_delivered`。若节点已向执行端发起注入但没有成功回执，结果为 `delivery_unknown`。恢复检查会跳过这种已经尝试的消息。

## Mac 桌面插件

「Cordate 科研工作台」是可选的 Codex 会话插件。用户要求安装或更新插件时，智能体按以下步骤操作。

1. 确认本机已安装带网页和 MCP 支持的 Cordate，默认的 `python3 scripts/bootstrap.py` 安装即可。用 `codex plugin add --help` 检查现有 Codex CLI 是否支持插件命令。若命令缺失，向用户说明缺少的前置条件。网页工作台可独立使用。
2. 进入包含 `.agents/plugins/marketplace.json` 的 Cordate 源码根目录。下面这条命令先把本地目录登记为插件来源，再安装清单中的工作台插件。请保留该源码目录，以便后续更新。

   ```bash
   codex plugin marketplace add "$PWD" && codex plugin add cordate-workbench@cordate-local
   ```

3. 运行 `codex plugin list --marketplace cordate-local --json`，核对已安装列表中包含 `cordate-workbench`。在加载插件的 Codex 会话中调用只读工具 `project_status`，能返回项目列表即表示工具可用，空列表也算成功。若当前会话尚未加载工具，在新会话里验证。汇报时区分已安装和已验证可调用。

框架安装程序或首次运行独立工作台会登记 Python 解释器。查看项目状态和搜索方案均可在首次绑定科研宿主之前使用。插件图标见[品牌资产](../assets/brand/README.md)。

| 对话任务 | 行为 |
| --- | --- |
| 打开工作台 | 复用本机首页，或启动首页并打开浏览器。可按名称打开本机课题。 |
| 查看项目情况 | 按课题汇总在线节点、运行或阻塞、最近确认的共享材料；点名后可展开节点、实例、步骤和用量。 |
| 管理项目 | 选择方案和题目创建、凭邀请码加入、打开已有节点、开始、暂停或继续研究。首次创建和加入后等待配置。指定本机标识可区分同名项目或节点。 |
| 管理配置目录 | 与网页、命令行共用目录清单，列举方案来源和扫描问题，显式重扫可比较上次扫描。 |
| 更新模型与价格 | 按插件的核价技能核对官方来源并发布到本机价目库；刷新执行端型号只查询本机目录。 |
| 配置执行环境 | 可在项目的实际执行节点检查或安装 Pi、Goal 及框架适配器，验证账号和型号。其他可选执行端包括 Codex、Claude Code 和 DeepSeek Harness。 |

### Claude Code 插件

在 Cordate 源码根目录运行 `claude --plugin-dir "$PWD/plugins/cordate-workbench"`，即可在该会话中使用工作台的工具和技能。可用 `claude plugin validate plugins/cordate-workbench` 检查清单。两个插件共用本机 Cordate 解释器，通过各自的 MCP 启动配置标记创建来源。[Claude Code 插件清单](https://code.claude.com/docs/en/plugins/manifest-reference)

### 在对话中创建课题

通过 Codex 插件新建课题，默认模型为 `gpt-6.2-astra`。通过 Claude Code 插件新建课题，默认模型为 `claude-fable-5-2`。此选择写入新课题的配置副本，覆盖各实例组、独立审核角色和流程步骤。方案中的 Pi 或宿主绑定可以继续使用；专用执行端需要切换时，使用创建端对应的 CLI。使用 Fable 5.2 时，方案中的 Codex 专属 `ultra` 映射为 `max`。用户指定其他模型时，在 `create` 预览中传入 `runtime.model`。网页和普通 CLI 创建仍按所选方案设置。

1. 给出原题，例如“创建二维闭曲面的薛定谔方程逐点收敛问题课题”。题面足够清楚时直接沿用。如果研究对象或目标含糊，智能体可拟一份扩写稿，注明补充的假设、范围或比较对象。
2. 插件用 `manage_project(action="create", problem=原题)` 准备预览。有扩写时通过 `proposed_problem` 附上完整草案。联网名片有缺项时先补所列字段，再接续原操作。
3. 预览返回本机可用方案及所选方案的运行默认值。告知用户默认执行端、模型、思考程度和组容量，以及网页和当前插件会话的调整入口。智能体询问要用哪个方案，给出推荐项和理由。数学问题优先推荐 Pharos，本例也可选 Danus 等其他可用方案。有草案时同时展示原题和完整扩写，供用户选用或修改。方案和最终题面可以一次确认。
4. 收到确认后，插件以 `action="confirm"`、原 `continuation` 和选定的 `configuration` 创建。沿用原题时可把原题传入 `problem`。若题面又有修改，先展示新预览再确认。取消用 `action="cancel"`。成功回执提供课题名、实际方案、目录和设置页，创建后等待用户开始研究。

在插件会话里可直接要求“查看这个课题的运行设置”或“把 Pharos 的 max 档 worker 调为 3 个”。插件调用 `manage_project(action="runtime", project=课题标识)` 查看当前设置。传入 `runtime={"capacities":{"workers_max":3}}` 只改指定项，`configuration` 可选定该课题已采用的其他方案。触发组的容量可填 `null` 表示不限，填 0 表示停止承接。新模型需要填入共享模型政策的预留名额时，插件说明涉及的政策，由发布节点确认。只指定 `configuration` 时可查看库中方案的初始值，传入修改和 `save_as` 可另存为新方案。课题调整也可使用回执中的网页入口。

指定 `project` 时使用本机工作台已登记的节点及其现有操作员权限。网页和 CLI 继续使用相同的项目创建、邀请校验、模型准入与状态接口。目录设置和执行环境安装只在本机管理入口可用。

**让桌面账户承接研究。** 在需要将桌面用作执行宿主时，把目标节点设为 `execution_source: host`，启动节点并完成登记。例如：

```bash
.venv/bin/python scripts/bind_desktop_plugin.py ./workspace/my-desktop-node \
  --url http://127.0.0.1:18845 --model 实际模型标识
```

绑定具体方案可以使用对应的 `/s/<方案标识>` 地址。绑定工具和启动研究动作会唤起已登记的控制器；已有控制器通过实例锁复用。工作台浏览和查看状态不会唤起研究调度。显式恢复已配置连续执行的节点时，桌面控制器可继续领取常驻及触发实例，实际执行仍需通过本轮准入。

已有桌面节点升级并重新加载新版节点和插件控制器后，用原绑定命令加 `--refresh-capabilities` 重新预检并更新本机已登记的宿主能力。此操作复用原宿主身份和凭证。对于已有的旧版临时线程，先由新版执行端按默认新会话完成一轮，再为研究者设置 `execution.session: {action: resume}`。项目材料仍由执行级科研工具按角色权限提交。

手动单轮位于项目管理的 `round` 操作。指定项目与 `execution_id` 可查已绑定宿主的轮次回执。桌面绑定记录依然保存在 `${XDG_CONFIG_HOME:-~/.config}/cordate/desktop-plugin.json`，宿主凭证在节点私有目录。DeepSeek Harness 可从同一源码包的 `plugins/deepseek-cordate-node` 加载本地插件 `@local/dsh-cordate-node`。其 bundle 通过官方 `@deepseek-ai/dsh-mcp-client` 连接同一节点；`mcp__research_node__node_status` 查询成员，`mcp__research_node__start_research_round` 委托绑定的宿主执行。首次测试可在隔离的 DSH profile 中加载该 bundle。

Codex 插件包装和桌面加载方法见 [OpenAI Docs](https://developers.openai.com/plugins/build/plugins)。

工作台插件在 `configuration_directories` 中用 `kind=projects` 管理课题目录和默认保存位置，`open_workbench(target="folder")` 直接打开所选课题的文件夹。联网操作返回 `needs_profile` 时，按 missing/invalid 补齐，调用 `manage_project(action="continue", continuation=原编号, node_profile=补充字段)`。可明确用 `use_defaults` 补齐已有课题。取消用 `cancel`。待办只保存在本次插件进程内，30 分钟后过期。

工作台插件还提供 `task_center` 与 `dispatch_task`：前者只读查看任务中心列表/详情或预览资格条件；后者在向用户展示规则、任务字段、资格条件、`max_claims`、派发模式与影响并取得确认后，通过 `/api/coordinator/tasks/dispatch` 主动派发科研任务。派发复用既有交办规则与状态回执，`request_id` 用于幂等，审核交接规则会被拒绝。`fields.dispatch_mode: "passive_claim"` 时只创建任务记录并进入任务池，不自动创建绑定执行；`eligible_groups` 只计入有效 `claimable` 的实例组（缺省 `count` 常驻组允许、`max_concurrent` 组不允许，显式 `claimable: true` 可开启），`dispatch.note` 说明任务进入任务池、本次派发不自动创建执行；`fields.max_claims` 随任务写入并回显在回执的 `requirements` 中。`active_trigger` 仍由运行器正常承接。详见[任务中心与资格派发](task-center.md)。
