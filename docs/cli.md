# Cordate 命令行与项目创建

命令行负责创建和校验七类配置、启动本地节点、导出邀请、准备加入配置，以及管理执行端的本地登录。`init` 和 `join` 都不会启动模型。创建目标必须为空；已有文件不会被覆盖。加入信息、私钥和登录凭证放在本地私有目录，不属于七类研究配置。

## 1. 选择模板与实际模型

普通项目必须明确传入自己实际可用的 `--model`。新项目将模型写入 `deployment.defaults.model`，并设置模板初始审核模型名单；实例组只需写与默认值不同的选择。可省略字段和必要科研条件见 [配置入门](configuration.md)。

### 七套科研参考配置

安装 `cordate-profiles` 后，模板由已安装包自动发现：

```sh
cordate init ./danus-project --template danus --model YOUR_ACTUAL_MODEL_ID
cordate init ./xean-project --template xean --model YOUR_ACTUAL_MODEL_ID
cordate init ./pharos-project --template pharos --model YOUR_ACTUAL_MODEL_ID
cordate init ./virtual-lab-project --template virtual_lab --model YOUR_ACTUAL_MODEL_ID
cordate init ./storm-project --template storm --model YOUR_ACTUAL_MODEL_ID
cordate init ./sciagents-project --template sciagents --model YOUR_ACTUAL_MODEL_ID
cordate init ./aletheia-project --template aletheia --model YOUR_ACTUAL_MODEL_ID
```

### 团队与论文模板

以下模板同样由内置包分发，且均已迁移到顶层 `tasks:` 任务协作模型（没有系统 `goal` 或材料触发器）：

```sh
cordate init ./software-team --template software_team --model YOUR_ACTUAL_MODEL_ID
cordate init ./film-crew --template film_crew --model YOUR_ACTUAL_MODEL_ID
cordate init ./public-opinion --template public_opinion --model YOUR_ACTUAL_MODEL_ID
cordate init ./paper-simplification --template paper-simplification --model YOUR_ACTUAL_MODEL_ID
cordate init ./paper-handoffs --template paper-handoffs --model YOUR_ACTUAL_MODEL_ID
```

创建或加入节点时可使用 `--display-name`、`--owner-name` 和 `--owner-email` 填写本节点资料。Danus 默认通过 Codex 用 `gpt-6.2-astra` 审核，允许的型号见 [Danus 说明](../examples/danus/README.md)。

Pharos 与 `pharos-simple` 默认使用 Codex App Server，其他参考案例通常默认使用 Pi。这些案例不设置硬限额，不重复填写空限额。用课题根目录的 `project.yaml` 配置科研题面，用 `agent-profiles/<方案标识>/agents.yaml` 配置本机实例及执行端。智能体配置的其他文件保存在同一目录。原提示词、状态权限、项目工具、宿主能力要求与具体差异见 [参考配置指南](reference-profiles.md)。`init --model` 不会验证账户实际权限。

这些模板也接受 `--execution-source host`、`--lan`、`--participation network`。能够创建配置不等于所选执行端满足能力要求；这些案例当前均使用普通轮次和原生状态工具，不额外要求原消息序列、独立消息层级或提交工具结束本轮。位置限制以各角色的 `placement` 为准：协调角色通常仅在主节点，Virtual Lab、STORM 的任务角色以及 Danus/Pharos/`pharos-simple` 的研究角色可按各自配置分布执行，Xean 与 SciAgents 的默认配置保留主节点限制。

### API 模板

```sh
cordate init ./my-research --template api --model YOUR_ACTUAL_MODEL_ID
cordate validate ./my-research
cordate doctor ./my-research
cordate run ./my-research --no-auto-drive
```

此模板默认 `configured_executor`、`pi`，保留原生两步研究 flow、材料触发与审核角色，不是已迁移模板使用的顶层 `tasks:` 任务协作模型；这里的 `tasks` 材料与 `goal` 字段按旧 API 模板的普通业务字段使用。调用真实服务前，请配置 Pi 对应供应商的本机凭证。

修改触发条件或全网处理数量时，编辑 `agents.yaml.triggers`；修改本节点能承接的数量时，编辑实例组 `max_concurrent`。角色文件中的 `task_completion` 定义何时结束，权限中的 `fields` 定义可见字段。完整最小示例见 [任务与事件触发](triggers.md)，不再编辑旧的角色 `activation`。

默认绑定本机回环地址时，直接打开工作台即可查看运行概况和共享材料。使用远程监听地址或指定 `--public-url` 时需要操作员凭证。

点击左上角的当前项目，可在本机已启动的工作台之间切换；同一课题的多个节点归在一起。每个工作台使用自身的登录状态。本机清单只列出通过回环地址启动的服务。

「创建智能体」可以独立保存一套可复用智能体配置，在「我的智能体配置」用同一智能体配置创建多个课题，或下载原生 ZIP。

「项目总览」读取课题根目录的题面和当前材料进展，角色的材料读写规则在首页智能体配置库内设计，项目发布节点在「运行设置 → Token 与权限」管理加入节点的授权。执行实例按配置里的角色折叠，展开后可单独选中一个实例。手机上先选角色，再选实例。对话页和运行详情都可以查看该实例的模型、思考档位和运行模式。

图谱首页按编号最多取 48 个起始节点。图中超过 48 个节点时，每个起始节点最多展示 3 条相邻关系，并补齐这些关系的端点。每个视图最多返回 144 条关系。图下分别列出全图节点数和本页显示数量。可以按标题或编号搜索整份图谱，打开一条事实查看正文，或按每页 48 条关系浏览它的直接邻居。侧栏的上游、下游计数只统计本页。画布点选浏览参考 [Danus 原版实现](https://github.com/frenzymath/Danus/blob/6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c/danus/observability/static/app.js#L108-L160)。

展开单个事实后，「下一页」按邻居编号、关系类型和方向从上一页末尾继续读取。多人协作中只修改事实正文或状态，已有关系的翻页位置保持稳定。浏览期间新增、且排序在当前位置之前的关系，回到首页重新浏览时可见。相同端点、类型和方向的多份证据在邻域中只显示一条关系，两种相反方向分别显示。

本机第一次请求图谱时，SQLite 建立节点索引，并按每批最多 512 条已有记录补建关系索引。首次请求等待建完，进程中断后下次请求接着建。后续写入随事务更新关系索引。索引占用本机磁盘，节点之间同步科研记录并各自维护索引。浏览邻居可直接从索引定位到深页，并按邻居与关系类型跳过重复索引项。图谱、总览和材料状态在后台查询后按当前节点读权返回。标题或编号的子串搜索仍会随待扫描范围增大而变慢。

首次打开含离线草稿的图谱时，本机按批建立草稿节点和关系索引。草稿变更或正式回执抵达时，索引在同一事务里更新。后续翻页直接读取该索引和对应正文，确认记录与可见草稿来自同一个 SQLite 读快照。

总览、图谱和材料状态查询在客户端断开时会停止 SQLite 扫描，并等待读连接释放。首次建索引期间，已经提交的批次可在下一次打开时继续，正在取消的未完成批次会回滚。

新项目的状态为空。第一次先以 `--no-auto-drive` 打开工作台，Mac 本机浏览器可自动进入管理模式，其他访问方式用 `.cordate/operator.token` 登录。此 API 模板需要两条初始任务。操作员可向节点的 `POST /api/state/append` 分别发送以下请求体，使用操作员凭证作为 Bearer token。

```json
{"material":"tasks","entry":{"domain":{"task_kind":"research","goal":"在这里填写你的具体研究问题、范围与预期输出。"}}}
```

```json
{"material":"tasks","entry":{"domain":{"task_kind":"project_completion","goal":"在这里明确哪些证据、成果或经过审核的负结果足以结束本项目。"}}}
```

确认两条记录均已提交后，关闭此次服务器，再用 `cordate run ./my-research` 启动自动执行。研究者不拥有直接新建任务的权限，任务应由操作员或配置允许的主控角色提供。没有任务的空模板不能被描述成已经具备科研输入。

**API 模板取消各层 token／执行时间硬限额，源文件省略没有实际约束的值。** 当前执行端不能保证一个完整轮次的严格总 token／时间上限时，框架不会把请求级输出上限冒充项目预算保证。没有硬限额意味着任务可持续消耗实际服务用量；通过网页项目控制、实例停止和完成记录管理运行。支持硬限制的宿主可以使用有界研究模板，但必须由可信控制器提供相应的实际能力与计量。

### 有界研究模板与其他执行端

```sh
cordate init ./bounded-research --template research --model YOUR_ACTUAL_MODEL_ID
cordate init ./codex-research --model YOUR_CODEX_MODEL --executor codex --unbounded
cordate init ./claude-research --model YOUR_CLAUDE_MODEL --executor claude --unbounded
cordate init ./deepseek-research --model YOUR_DEEPSEEK_MODEL --executor deepseek --unbounded
```

`research` 保留示例中的有限轮次／flow 限额，默认使用宿主模式。`--unbounded` 是明确取消所有层级硬限额的选择，不只是改根配置。`--executor` 可选 `pi`、`codex`、`claude`、`deepseek`，指定时默认使用独立执行端模式；`--execution-source host` 可以显式改为宿主模式。DeepSeek 使用官方 SDK 与 `dsh` 命令，不查找虚构的 `deepseek-harness` 可执行文件。

Codex 执行配置统一使用 App Server 多会话适配器。启动前核验本机协议、实际模型和工具隔离能力。

`doctor` 检查 Python 依赖和 PATH 中的 `codex/claude/dsh`。传入项目目录后，默认 DeepSeek 配置另检查 SDK 自带的运行程序，显式相对路径按项目目录解析。该命令不调用模型。

### 无凭证核心演示

```sh
cordate demo --workspace ./workspace/demo
```

演示运行真实核心状态、权限、提案、审核与控制流程，以确定性控制器代替语言模型。`--template demo` 只用于这类测试与演示，不代表真实模型能力。

## 2. Pi 执行端

选择 `--executor pi`，并用 `--model` 指定本机 Pi 目录中的型号。首次执行时会提示并安装 Pi 和 Goal 扩展。工作台的执行端设置可提前完成安装和模型选择。详见[执行端说明](executors.md)。

## 3. 创建网络和加入节点

离线导入加入文件时，程序核对发布者签名、项目和绑定的节点身份。限时邀请的有效期在联网申请资料和入网时由提供服务的节点检查。离线准备成功后，仍需取得仲裁节点的正式入网决定。

先在初始节点创建并运行网络项目：

```sh
cordate init ./network-project --template api --model YOUR_ACTUAL_MODEL_ID --participation network --node-id node-a
cordate run ./network-project
```

`--participation network` 是创建命令的选项，会生成 `project.network`；YAML 中不再填写 `project.participation`。网络依赖需要安装，默认使用免费的公共连接设施。在发布者节点上生成共享加入 token。默认上限为 **100 个不同节点**；要为某一批设备设置其它上限，在生成时指定 `--max-nodes 5` 等正整数。

```sh
cordate join-token --trusted-replica --url http://127.0.0.1:8765 --token-file ./network-project/.cordate/operator.token
```

命令输出一条可复制的 `cordate-join1.` 字符串。将同一个 token 发给参与者。在每个成员机器上选一个唯一的节点 ID，执行以下命令并按提示粘贴。需要 Tailscale 直连时，两端按[网络配置](network.md)设置地址，在加入命令追加 `--lan`。

```sh
cordate join ./node-b-project --token --node-id node-b --execution-source configured_executor
cordate validate ./node-b-project
cordate run ./node-b-project
```

也可用 `cordate join ./node-b-project --token - --node-id node-b < join-token.txt` 从私有文本文件读入。共享的是加入 token；发布者的 `operator.token` 留在本机。新节点通过 token 自带的联系地址下载当前签名配置，并建立自己的节点密钥。运行节点且成功取得成员资格后才计数。重启或使用原节点 ID 和原密钥重新入网复用原名额；离网不退还，加入失败不消耗名额。不同 token 分别计数。拿错项目、地址失效或 token 已满时，请联系发布者。

**按角色签发节点 token** 使用 `--role` 选择允许执行的角色。可重复传入，例如 `--role worker --role helper`。发布节点按签发时的角色配置合并材料权限。已有的 `--policy` JSON 文件也可使用 `{"roles":["researcher"]}`，显式提供的 `materials` 仅可进一步收窄授权。

```sh
cordate join-token --url http://127.0.0.1:8765 --token-file ./network-project/.cordate/operator.token --role researcher
cordate join ./contributor --token --node-id contributor-a --execution-source configured_executor
cordate run ./contributor
```

节点沿用智能体配置指定的执行端、单轮循环或 flow。节点管理员可访问完整共享副本；框架按 token 限制该节点可运行的角色和材料读写。节点与实例私有材料使用同一份 token 授权矩阵，分区仅保存在所属机器。

**单节点邀请文件**仍适用于提前绑定节点 ID、公钥或离线准备配置的场景。另一终端从已经运行的发布者节点导出针对 `node-b` 的加入信息：

```sh
cordate invite --url http://127.0.0.1:8765 --token-file ./network-project/.cordate/operator.token --node-id node-b --output ./node-b-join.json
```

邀请命令调用受保护的 `/api/network/invite`，请求原发布者签名的加密配置包。输出文件以 `0600` 创建，包含加入所需的秘密；终端只显示保存位置、项目和被邀请节点。不要把这个 JSON 放进公共仓库。已有输出文件会被拒绝，避免意外覆盖另一份凭证。

把文件通过受信任的方式交给节点 B，在 B 上执行：

```sh
cordate join ./node-b-join.json ./node-b-project --node-id node-b --execution-source host
cordate validate ./node-b-project
cordate run ./node-b-project
```

也可选择 `--execution-source configured_executor --executor pi`。`--model` 只修改本节点的执行选择，仍须符合发布者的审核模型等共同限制；加入命令不会改写共同模型策略。

`join` 先验证加密包 MD5、发布者签名、SHA-256 与共同配置指纹，再验证邀请绑定的项目、节点和有效期。只提取七类配置；任意其他目录、越界路径或已有目标文件都会被拒绝。之后自动准备本节点独立的身份私钥、默认状态目录和本地加入信息文件，无需手写这些内部路径。主节点专属角色在非主节点默认关闭。正式成员确认、状态同步与是否可以开工由 `run` 后的网络协议完成，`join` 成功不等于已经加入活跃成员集。

如果邀请绑定了特定端点公钥，加入时还需 `--endpoint-key /path/to/matching.key`，使用对应的已有 `0600` 私钥。没有匹配私钥的邀请不能通过核验；框架不会伪造另一把等价身份。

## 4. 完全局域网

初始节点：

```sh
cordate init ./lan-project --template api --model YOUR_ACTUAL_MODEL_ID --node-id node-a --lan
cordate run ./lan-project
```

`--lan` 创建网络项目，并明确设置：

```yaml
deployment:
  network:
    iroh:
      relay_profile: disabled
```

`disabled` 同时默认关闭公共地址发现，无需重复声明。加入节点使用 `join ... --lan`。加入文件包含已知节点的直接联系信息；节点需要能通过局域网地址互通并允许相应 UDP 通信。此模式不依赖公共中继或公共地址发现。连接模式不等于模型服务离线可用；若模型仍托管在外部服务，执行端需要其自身的网络连接。

可在初始节点本机使用 loopback HTTP 导出邀请，再传递加入文件。跨机器调用带 bearer 的控制接口必须使用 HTTPS；即使地址属于局域网，CLI 也不会在普通公网／局域网 HTTP 连接上发送操作员或宿主凭证。需要远程工作台时使用自己的 TLS 反向代理，并在 `run --public-url https://...` 指定公开地址。

## 5. 宿主控制器登记与 MCP

把可信宿主控制器实测的能力写入 JSON。例如，未实现严格限额的宿主应明确声明这些能力为 false：

```json
{"context_isolation":true,"separate_system_prompt":true,"tools":true,"resume_session":true,"usage_tokens":true,"usage_time":true,"hard_token_limit":false,"hard_time_limit":false,"end_on_tool":false,"separate_system_prompt":false,"conversation_messages":false}
```

```sh
cordate host-register --url http://127.0.0.1:8765 --token-file ./project/.cordate/operator.token --name my-controller --model YOUR_ACTUAL_MODEL_ID --capabilities ./host-capabilities.json --output ./host-credential.json
```

输出 JSON 以 `0600` 保存，控制器读取其中的 `token` 字段交给 `HostClient`。这个 host token 只能由控制器使用，不能交给模型。控制器为具体执行领取的 execution token 才能接入工具桥。

```sh
cordate mcp-proxy --url http://127.0.0.1:8765/mcp --token-file ./execution.token
```

这里的 `execution.token` 是只含执行 token 文本的私有文件。代理仅转发模型工具协议，不提供生命周期、用量报告或配置编辑能力。MCP 同一 session 的重传会复用调用身份；重新初始化 session 后，不能自动重放旧 session 中结果未明的调用。需要跨连接恢复的控制器优先使用 HTTP 工具入口，并持续保留原 `X-Tool-Call-Id`。

## 6. 常见明确失败

| 诊断 | 处理 |
|---|---|
| `model_required` | 使用 `--model` 指定实际模型，不能把模板型号当作可用性证明。 |
| `capability_mismatch` | 执行端不能兑现配置要求；换具备能力的执行端，或明确调整限额／模式。 |
| `model_forbidden` | 本地模型不符合发布者角色策略；选择获准模型。 |
| `destination_not_empty` / `file_exists` | 换新的空项目目录或输出文件，现有数据未被覆盖。 |
| `publication_checksum` / `invalid_signature` | 重新向受信任的节点取得完整加入文件，不跳过核验。 |
| `invalid_invitation` | 检查节点 ID、端点公钥绑定、项目和有效期。 |
| `unsafe_url` | 控制接口使用 HTTPS，或在节点本机使用 loopback HTTP。 |
| `effects_pending` | 查询原调用的状态／回执；不要用新的调用 ID 重做结果未明的副作用。 |

没有执行端、凭证、模型或网络条件时，命令会给出明确错误。安装检查和单机自动化测试不构成外部服务或跨 NAT 实网验收。

已有课题可以在停止本节点后运行 `cordate migrate-spaces 课题目录 --name 方案名`。迁移使用节点独占锁，并将同一份数据库和内容目录移动到课题内的 `research-state/` 目录。

在首页「项目」标签点击「创建项目」。默认创建本地项目，填写研究题目、核对推荐的智能体方案后即可确认创建。要与其他节点协作，选择「联网项目」。确认创建时，工作台会检查节点名称、联系人和一种联系方式，只要求补齐缺项。识别到数学题面时推荐 Pharos，也可直接选择其他内置或自定义方案。工作台以题目首行作为初始项目名称，创建后打开本机项目。「加入项目」只需粘贴发布节点签发的邀请码。工作台核验签名，创建本机节点身份，等待成员确认和共享状态同步，然后进入同一课题。在同一台机器上重复使用同一邀请码会打开已有节点。关闭节点后，可在首页按原身份重新打开。创建或加入后，点击课题右上角「启动运行」才开始承接任务；含未绑定模型的配置可在开始前补齐。本机浏览器管理身份沿用工作台已有的验证方式。

运行 `cordate workbench` 会在前台启动独立工作台，并显示首页网址 `http://127.0.0.1:8764/`。可用 `--port` 指定其他端口。在同一端口重复运行时，命令会提示工作台已在运行，显示网址并以状态码 0 退出。如果该端口被其他服务占用，命令会提示改用其他端口。

首页默认打开「项目」，列出运行中的本机节点及已保存的项目。「创建智能体」下的「创建工具」提供智能体配置、流程创建和配置库入口。「说明文档」从角色、材料和实例组讲起，用文献摘录与复核的例子说明怎样配置和运行课题。「维护」提供更新维护清单、模型 API 价目表与工作台设置。进入课题后只显示本课题的资料、配置和执行情况，可点「返回项目列表」回到首页。节点根地址同样提供首页；选择节点后进入其当前执行智能体配置。带明确页面的旧书签仍可打开。

在网页或插件打开已关闭的托管课题时，本机节点以待启动模式打开。点击课题右上角「启动运行」或使用插件启动才恢复分派。运行中点「停止运行」会停止分派新轮次，并由执行端在控制检查时停止当前执行。节点工作台可继续浏览，也可再次启动。CLI 也可使用 `cordate run 目录 --open-idle`。直接运行原有的 `run` 命令沿用课题已保存的运行模式。

`cordate directories add /绝对路径` 登记方案目录，`directories scan` 查看新增、变更与当前不可见的方案，`directories list` 列出路径与当前结果，`directories remove /绝对路径` 移除登记。源码环境的 `scripts/bootstrap.py` 会将运行解释器登记给桌面插件。


`cordate directories --kind projects add /绝对路径` 登记课题或其父目录，`default /绝对路径` 设置默认创建位置，`default` 恢复系统位置。`project list` 列出课题，`open-folder <本机标识或名称>` 打开文件管理器。`project create --configuration <方案> --problem <题面> --parent <已登记父目录>` 可以为本次创建指定位置。CLI 的显式 init/join 目录参数始终按给定路径使用。

联网 init/join、run 以及 project start/resume 会检查名片。可传 `--display-name`、`--owner-name` 和 `--owner-email`、`--owner-phone`、`--owner-wechat` 中的一项。交互终端只询问缺项，按原命令继续，输入 `/cancel` 可取消。已有课题可以用 `--use-default-profile` 从本机默认名片补缺。无终端时输出结构化缺项；显式使用 `--prompt-profile` 可从标准输入补齐后在当前进程继续。

使用 `cordate project create --problem "二维闭曲面的薛定谔方程逐点收敛问题"` 时，终端会显示题面并提示选择方案，回车接受推荐的 Pharos。在非交互环境中，先返回预览，确认后用原命令加 `--configuration pharos` 创建。用 `cordate init` 初始化目录时也可传 `--problem` 和已确认的 `--template`。
