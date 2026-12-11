# v0.21.0 实现验证报告

## 二次原项目核对与最终快照验收（2026-11-17，当前结果）

当前验收在独立源码快照执行：**561 项完整回归全部通过，0 跳过、0 失败、0 错误**。七套科研方案、程序硬边界与原文哈希均复验。本轮新增14项行为场景，并核对共享读取器一致性与引用允许状态；科学结论是受控输入，没有发送供应商模型推理请求。逐项原源码出处与修正见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。

期间工作区其它会话继续修改界面/网络文件，因此没有声称整个活动工作区长期不变。最终快照完整测试通过后，确认本次科研配置、涉及的核心改动及测试共1113份与工作区逐字相同；见 [fidelity-source-verification.json](fidelity-source-verification.json)。这不是把不同源码版本的测试结果拼在一起。

三个 wheel 从干净快照重建，无 __pycache__/pyc；独立 venv 从 wheel 的 site-packages 加载，七套真实 CLI 初始化、Node 准备/关闭通过，520份未替换模板文件匹配，确定性演示完成、科研扩展数0。第三方依赖复用原 venv 依赖池，pypdf 实际7.1.0，未声称全新下载所有依赖。详见 [install-verification.json](install-verification.json)。

状态允许列表另用双节点真实 SQLite 与确认协议验证：tentative/valid 可引用，withdrawn 后新引用被两端共同拒绝，头与记录一致。该项是内存测试传输，非公网实测；见 [fidelity-reference-network-verification.json](fidelity-reference-network-verification.json)。

复查覆盖原科学指令、实际阶段输入、真实工具/资料、权限独立性、失败修订撤销、停止恢复。最后复查没有新的可修正科研流程差异；闭源模型内部编排、随机输出、原缓存/时钟和 Pharos 通用计算环境等必要平台差异仍明示，不声称科研效果等价。旧版533项及其它早期数字为历史背景，不叠加为本次结果。


## 原项目行为与提案权限复验（2026-11-17）

本次以原始 Danus/Pharos 固定提交的源码、契约和技能为基准，修正默认模板；其余五套参考方案也核对原科学指令与现有流程。逐项差异、保留范围和已有课题迁移见 [upstream-profile-fidelity.md](upstream-profile-fidelity.md)。运行器新增通用 `task_completion.after_round`，只让启用角色在任务达标后完成当前轮交接再退出；默认立即停止、显式停工和限额保持。

执行 `.venv/bin/python scripts/run_tests.py --report docs/verification-results.json`，**533 项全部通过，0 跳过、0 失败、0 错误**。实际环境具备 MCP/iroh，本次不沿用下方较早报告的缺依赖结论。测试包括真实状态/权限/运行器、提案修订、词表回流、晋升后不打断交接、默认任务完成停止、七套原文校验，以及原有科研流程、执行端、工具和网络回归。科学判断使用受控输入，未发送供应商真实模型推理请求。

三个 wheel 已重新构建，单独临时 venv 安装后从 site-packages 装载：七套模板真实 CLI 初始化、配置准备与节点关闭全部成功，509 份不含初始化替换的模板文件逐字比对，科研扩展数均为 0，确定性演示完成，未发送模型请求。环境复用本项目 venv 的第三方依赖路径，框架三个包实际从独立 venv 的 wheel 安装目录加载；这不是全新下载全部依赖的隔离测试。结果见 [install-verification.json](install-verification.json)。

`test_upstream_profile_fidelity` 的 7 项专门回归涵盖：非空项目种子与通用词表进入实际轮次；事实审核后词表登记与其它 worker 复用；pending 定义不能成为正式前提；同 ID 新版本拒绝旧审查；Danus helper 无成果不能结束或写事实；Pharos 指导/检查点隔离；原科学段落实际进入运行上下文。配置测试另核对 after_round 的布尔类型、源文件默认值与共同配置版本。词表登记及恢复整理仍是明确角色责任，不宣称数据库自动合并或真实模型必然遵循。

七套 profiles 资源已同步 examples，`scripts/sync_reference_templates.py --check` 通过。本次之前的 JSON 另存 [回归历史](history/verification-results-before-profile-fidelity-2026-11-17.json) 和 [安装历史](history/install-verification-before-profile-fidelity-2026-11-17.json)。下文保留较早检验背景与当时边界，不叠加为本次结果。


## 配置编辑器跨方案与思考程度（2026-11-14）

用相互独立的本地节点运行 Danus、Pharos、Xean、STORM、SciAgents、Virtual Lab、research、api 和 demo。Chrome 在每个配置页选择实例组、保存 high 并读取存盘的项目配置，打开提示词、资料、流程、准入、节点和文件视图。核对了 Virtual Lab 的 lab.json、STORM 的 research.json、SciAgents 的 graph.json 和 research 的流程步骤提示词。该检查验证编辑器和配置加载，不代表各方案都完成了实际科研任务。

回环测试中，真实 Codex App Server 向本地服务发送 high，随后清除配置并续接同一线程时发送模型目录默认值 low。Claude Code 2.1.268 发出 high，DeepSeek Harness SDK 发出 max。Responses 适配器的传输测试核对了 effort 覆盖以及其他 reasoning 选项的保留。上述测试使用受控模型响应。

## 工作台会话记录

独立本机节点与 Chrome 的验收使用 85 条合成对话消息。打开会话加载 30 条，上滚两次分别追加 30、25 条；翻阅期间新增 35 条，原可见消息的位置偏移不足 1 像素。运行器和网页接口测试覆盖节点重启、flow 中引用先前会话、分页期间插入和更新消息、操作员授权、跨实例查询隔离及重复输出报告。Codex App Server 在本机回环测试中确认了绑定当前 turn 的 `turn/steer`，随后的模型请求包含用户插入的文本。

## 跨轮会话与按执行计量（2026-11-13）

使用本机回环 HTTP 服务提供合成模型响应，在隔离的测试项目中运行真实客户端。Codex App Server 0.167.0-alpha.3.2 在两步 flow 中跨进程恢复同一线程；第二步请求包含第一步的输入。普通循环经 Claude Code 2.1.268 恢复同一 ID，服务端收到了首轮用户任务、助手回答和本轮任务。DeepSeek Harness SDK 0.2.1rc2 同样在重建 SDK 客户端后将首轮任务带入第二轮。三个客户端均报告两笔 14 和 28 tokens；Codex 和 Claude 的运行器账本各结算 42 tokens。模型计量来自受控响应，本次没有调用供应商在线推理服务。Claude 使用临时安装的兼容版本，系统原安装版本为 2.1.231。

## 离线成员、仲裁与本机结算（2026-11-13）

352 项回归测试全部通过，包含真实 iroh 传输与受控分区测试。两个科研节点在仲裁不可达时交换了作者签名的笔记；作者节点退出后，另一节点仍能提交原稿，正式共享记录只有一条。测试覆盖同一任务的租约到期和重新领取、旧执行提交研究笔记、过期的写权和重复账单、本地读取待同步记录、真实退出后结束本机轮次，以及仲裁节点在决定持久化后重启。

在带边域三维特征函数估计课题中，Mac 主节点和桌面插件节点升级后复用了原项目和成员身份。两台 Ubuntu 节点离线期间，原序号 1793 的桌面结束回执得到确认，两台 Mac 均记录了该轮的 80,636 tokens。项目共同配置随后启用了三种材料的离线追加。Ubuntu 实机的新版重连仍待该主机上线。对一次更早的 Mac DeepSeek 调用，原执行端返回 `recovery_unsupported`，该轮继续保留未知状态。


## 桌面研究者自动续轮和触发审核（2026-11-13）

实网节点 `mac-desktop` 从一次性测试配置切换到常驻研究者 1 个、审核承接容量 1 个。桌面控制器自动启动了连续的研究轮次，项目记录中出现了该节点提交且被接受的候选。部分研究轮次因后端或控制条件而提前结束；控制器按核心回执与当前资格继续调度。

隔离的 Danus 节点使用同一控制器和真实的桌面 `gpt-6.1-sol`。审核者自动领取一条明确绑定的待审提案，执行 7 次科研工具调用，写入审核意见并将提案标为 accepted。框架发现任务完成后停止该轮，执行端确认退出。此受控提案用于验证调度和状态变更。回归另外覆盖常驻研究者与触发审核并发启动、已领取执行权的轮次不被重复启动。

## Mac 宿主插件及 DeepSeek Harness 插件（2026-11-13）

Mac 新节点以 `host` 模式，通过共享 token 加入当前科研项目，额度从 0/100 增至 1/100。Mac 桌面版随附的 Codex App Server 从插件目录识别并启用 `research-node`。通过其 MCP 工具读取四个成员、领取一轮研究任务，并以 `gpt-6.1-sol` 调用了 `state.query`。指定的文献查询轮次回报 completed，实测用量为 24,395 tokens。早先的开放任务虽有工具调用但最终失败。验收入口为桌面版 App Server 的程序接口。

DeepSeek Harness 桌面发行版 0.2.1-rc.3 在独立的临时 `sdk-minimal` 配置中加载 `@local/dsh-research-node`。真实 `deepseek-flash` 会话通过官方 MCP 客户端调用一次 `mcp__research_node__node_status`，返回节点 `mac-desktop`、四个成员和就绪状态。这次验收覆盖 Harness 作为插件宿主读取网络状态。用户日常 desktop profile 中的安装及 GUI 聊天内调用未在此次验收范围内。

## 限额加入 token（2026-11-13）

真实 iroh 节点测试验证了两个节点先后领取同一 token 的配置、并发竞争最后一个名额、成功加入后复制用量、重启、退出、原密钥重新加入，以及新 token 的独立额度。测试还覆盖签名篡改、替换密钥、非法上限与未认证的签发请求。347 项回归测试通过。

当前测试网的 Mac 发布者通过 CLI 创建了默认 100 个名额的 token。Ubuntu 通过 Tailscale 直接使用 token 获取并校验了签名配置，该次只进行了 `join`，用量为 0。三个原成员恢复就绪并继续运行。网页已验证发布者可以设置名额，初始值为 100。

## Danus 审核模型与节点资料（2026-11-13）

三节点实测使用一个 Mac 主节点和 Ubuntu 上两个独立成员。Ubuntu Codex 节点通过 App Server 运行 `gpt-6.1-sol`，在共享的 `review_feedback` 写入了首份退修意见。三个节点的工作台使用经认证的成员资料显示名称、所有者和邮箱。测试身份仅写入本次课题。

共同准入策略允许 `gpt-6-sol`、`gpt-6-astra`、`gpt-6.1-sol` 和 `gpt-6.1-astra`。更换为 `deepseek-flash` 的审核配置被拒绝。回环探针检查顶层工具和内嵌的工具清单；科研轮次仍按实际身份逐次核验工具权限。346 项回归通过，六个可选方案均通过安装验证。

## 共享配置与通用工作台（2026-11-13）

[344 项回归测试](verification-results.json)全部通过。双节点测试覆盖签名加入、发布、原课题目录的本地覆盖及重启。安装三个 wheel 后，逐一初始化并启动[六个科研方案](install-verification.json)，核对继承的文件字节并完成数值演示。

现有 Dirichlet 课题的两个 Mac 节点迁移到同一已签名配置快照，每节点只保留三个不同的文件；比较迁移前后的全部有效配置文件、共同版本及 SQLite 研究记录，结果一致，项目仍暂停。Chrome 实测主节点在只读和管理模式都只显示 1 个常驻槽位；完整 API 的 24 条历史记录仍在。点击图谱、提案和共享记忆可以打开记录。在 STORM 实例中，8 份共享材料可浏览，不存在的图谱入口会隐藏；390 像素宽的页面未出现横向滚动。本轮没有调用科研模型，也没有计入跨机 Ubuntu 验收。

## Danus 实机复验（2026-11-12）

修补后在 macOS / Python 3.11.5 运行 338 项测试，全部通过，含 MCP 客户端和真实 iroh 端点。另从官方仓库检出 `codex` 分支提交 `6d92e8d415933ca2ef52fd1a4da73fdfcd418f1c`，逐字节核对 Danus 归档 88/88，并运行原版 core、gateway、verify 自测。

两个独立 Mac 进程以签名邀请组网。worker 用 DeepSeek Harness 提交三角和的证明，主节点 verifier 接受并入图，随后按需启动 main，引用该事实结案。两个节点的提交头、事实和完成记录一致。原版 Danus `verify` 服务函数对同一份命题和证明调用订阅 Codex，给出 `correct`，无错误或缺口。该测试覆盖提案、独立审核、事实入图及结案。原版的内容寻址、自动级联撤销和论文生成仍有差异。可复核的证明、裁决及记录 ID 见 [实测记录](../../examples/danus/danus-live-verification.json)。

反向对照使用同一错误归纳证明。原版返回 `wrong`，框架 verifier 记录 `needs_revision` 和修订理由，事实图保持为空。三个修正版 wheel 的独立安装目录也已通过六个模板初始化与内置演示验证。

下文保留修补前的 Linux 基线。

本轮基于用户上传的 v0.20.0 修补科研状态审计缺口。数据来自实际执行的 [测试记录](verification-results.json) 与 [安装验证](install-verification.json)，没有把此前版本的结果当成本轮结果。

## 实际结果

**共运行 335 项测试：331 项通过、0 项失败、0 项错误、4 项跳过。** Python 3.13.5 / Linux；耗时 36.16 秒；结束时间 `2026-11-12T14:20:39.033178+00:00`。

```bash
python scripts/run_tests.py --report docs/verification-results.json
```

| 模块 | 项数 | 本轮结果 |
| --- | ---: | --- |
| test_auth | 5 | 全部通过 |
| test_bound_task_permissions | 5 | 全部通过 |
| test_cli | 14 | 全部通过 |
| test_config | 42 | 全部通过 |
| test_config_tools | 8 | 全部通过 |
| test_executors | 34 | 全部通过 |
| test_factgraph_profiles | 10 | 全部通过 |
| test_integration | 16 | 15 通过；1 跳过 |
| test_network | 18 | 16 通过；2 跳过 |
| test_node_network | 1 | 0 通过；1 跳过 |
| test_project_scripts | 10 | 全部通过 |
| test_reference_configs | 12 | 全部通过 |
| test_reference_extensions | 10 | 全部通过 |
| test_research_state_repairs | 18 | 全部通过 |
| test_runtime | 34 | 全部通过 |
| test_sciagents_profile | 7 | 全部通过 |
| test_state | 20 | 全部通过 |
| test_storm_profile | 9 | 全部通过 |
| test_tools | 20 | 全部通过 |
| test_triggers | 14 | 全部通过 |
| test_virtual_lab_profile | 10 | 全部通过 |
| test_worker_isolation | 10 | 全部通过 |
| test_xean_profile_invariants | 8 | 全部通过 |

## 跳过项与环境边界

- `test_integration.WebIntegrationTests.test_official_mcp_client_interoperability`：Install the host extra to test the official MCP client
- `test_network.NetworkTests.test_real_iroh_lan_two_nodes_join_and_unanimous_commit`：Official optional iroh wheel is not installed
- `test_network.NetworkTests.test_real_iroh_shared_file_and_new_member_checkpoint`：Official optional iroh wheel is not installed
- `test_node_network.NodeNetworkTests.test_cli_join_publication_local_choices_and_original_root_restart`：optional iroh transport is not installed

当前环境未安装可选 MCP / iroh；尝试安装时外部包索引 DNS 连接失败。因此没有重新验证官方 MCP 客户端、真实 iroh 端点或跨进程加入。缺依赖不表示这些功能已被删除，也不能把跳过记成通过。新加入的双节点引用条件测试使用内存传输与真实 SQLite/成员及提交协议，不能代替网络穿透测试。

本轮源码和安装验证分别使用独立 venv，但启用了 `system-site-packages` 复用已有依赖，不是完全隔离、全新下载的依赖环境。验证脚本检查三个项目包实际从已安装 wheel 的 site-packages 导入，而非源码目录。实际版本记录在 JSON 和 [requirements-tested.txt](../requirements-tested.txt)。

## 新增的 18 项修补回归

`tests/test_research_state_repairs.py` 使用真实状态服务、Runtime、工具权限和数据库，模型决策以受控输入提供：

- Danus / Pharos 的共享 glossary 由审核者写入，研究者可以跨实例读取，事实引用具体定义；修改定义保留历史，禁止新事实使用作废定义。
- 书目更正追加到 sources.corrects，事实 ID、事实正文和后继引用保持不变；普通研究者不能偷改旧来源。
- 共享记忆状态可以随证据变化；worker 限本人记录，main 可整理，支持/反驳需要理由和依据。
- 审核报告 summary、critical_errors、gaps 必填；缺字段与明确空错误列表分开。
- Pharos helper、Xean 检查与盲证明、Virtual Lab 发言/会议、SciAgents 工作项无实际成果引用时不能 done；引用不证明科研内容充分。
- 普通 recheck_tasks 触发现有 verifier，仍能读取完整事实依赖，实际处置和报告提交后结案；与普通审核复用模型政策和串行名额。
- 新事实的直接前提条件在提交时重查；错误材料、void 或未验证直接前提被拒绝。隐藏元数据不因条件写入而泄露，历史引用继续允许失效记录。
- 两节点共同拒绝引用刚被撤回前提的新结论；确认头一致，未产生额外记录。
- Virtual Lab 按文献/片段保存来源，查询记录与空结果/失败分离，没有伪造来源记录。
- Pharos 的配置脚本实际运行精确有理数运算；有限整数网格通过仍可有区间内反例，拒绝代码输入，不管理研究状态。

旧案例测试的合法完成路径已同步为先提交实际产物、再附其引用结案。对原先可引用失效直接前提的断言也改为当前显式条件规则；未加条件的历史引用仍有正向测试。

## 安装与配置验证

三个 `0.21.0` wheel 已构建并从 site-packages 装载。执行：

```bash
python scripts/verify_installed.py --wheels /path/to/wheels --report docs/install-verification.json
```

六套配置均通过真实 CLI 初始化、完整配置加载、状态准备和节点正常关闭。科研运行扩展数量均为 **0**。配置专有计算/检索仍放在 tools/scripts，不写入核心科研控制器。

模板比对将生成的 project.yaml 排除，其余 452 份文件逐字比对；原始归档哈希由 reference-config tests 核验。内置确定性演示完成，项目结束且资源预留释放。没有 API Key，不发送模型推理请求。

## 本轮没有声称完成的工作

没有真实 LLM 的科学判断或数学正确性评估；没有实际云账户 OAuth 授权、真实公网 NAT/中继故障、桌面宿主自动化、Windows/macOS 实机测试。依赖复查是明示的角色任务，不是后台自动传递失效算法；引用条件只检查被声明的直接引用，不证明传递闭包或数学内容。Pharos 只补有限多项式实验工具，不等于任意代码计算、完整 CAS 或上游 compute 后端。

本次专门完成科研状态审计修补。此前独立的运行概览补充包与“全部默认项”参考模板尚未合入本包，不能仅凭版本号推断已经支持。

## 迁移

新增/修改状态 schema 的模板应创建新工作目录。旧数据不会自动迁移；导出、定义/出处拆分、依赖映射和重新审核的实际流程见 [科研状态修补说明](research-state-repairs.md)。原始提示词、上游源码与许可证归档保持原样。

历史证据单独保存在 [history/verification-v0.20.0.md](history/verification-v0.20.0.md)，明确属于旧版，不叠加计算为本轮通过项。
