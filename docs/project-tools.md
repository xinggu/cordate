# 配置自带科研工具与脚本

本项目用简单文件和角色配置表达科研流程。状态管理、工作交接、选材和成果展示优先由原生框架完成；只有现有能力确实不能执行的必要科研操作，才引入工具脚本。制作新案例必须先阅读 [科研案例适配规范](profile-adaptation.md) 和根目录 AGENTS.md。

事实、笔记、图谱、来源、引文、会议、反馈和报告直接使用 `state.*`；任务模板的协作任务通过 `tasks` 合同与 `task.*` 命令交接，旧模板的任务派发由材料触发完成。普通提示词组装、发言顺序、重复隔离、图导入和阶段依赖，都不能仅因上游用了 Python 就继续保留控制器。研究者使用本项目网页查看材料，无需复制上游展示或数据适配层。

普通工具只负责明确的计算或外部操作。说明、实现、依赖随配置文件夹分发；框架 tools 模块负责统一加载、调用、权限、参数/结果校验和调用去重。

## 1. 普通工具：一个声明，一个函数

在配置中创建 `tools/square.md`：

```yaml
---
description: 计算一个有限数的平方。
implementation: script:tools/scripts/math_tools.py:square
input_schema:
  type: object
  properties:
    x: {type: number, minimum: -1000000, maximum: 1000000, description: 有限输入。}
  required: [x]
  additionalProperties: false
output_schema:
  type: object
  properties:
    value: {type: number, description: 输入的平方。}
  required: [value]
  additionalProperties: false
---
调用前说明输入数值的含义；结果只表示本次计算。
```

实现保存在同一配置的 `tools/scripts/math_tools.py`：

```python
def square(arguments, context):
    context.checkpoint()
    return {"value": arguments["x"] ** 2}
```

调用名默认使用文件名，此处是 `square`。若需要 `custom.square` 这个名称，可在 frontmatter 显式写 `id: custom.square`。角色或实例组的 `tools` 按这个实际调用名选择工具；省略 `tools` 不额外收窄可用工具，`tools: []` 不开放工具。无须修改框架启动程序或另建专门的 Python 插件包。

入口格式固定为 `script:tools/scripts/<模块>.py:<函数>`，只接受配置内规范的相对路径。工具函数统一接收 `(arguments, context)`。输入输出 schema 沿用原工具系统，结果不是任意 Python 对象。

| `execution` | 函数形式 | 运行方式 |
| --- | --- | --- |
| `thread` | `def` | 普通线程；默认值 |
| `async` | `async def` | 异步调用，适合 HTTP 等操作 |
| `process` | `def` | 独立 spawn 进程读取本轮绑定的脚本版本，状态调用经父进程 RPC |

相对导入可引用同一个 `tools/scripts/` 下的辅助模块，JSON 等配套数据也放在那里。第三方依赖写入 `tools/requirements.txt`，按节点实际环境安装；配置同步不会自动执行 pip。现有管理员手动注册 handler 的接口仍保留，供已有集成使用。

## 2. 状态权限与科研语义

材料可选用独立的 propose 权限。作者提交或在原 ID 上修订，审核者通过材料状态转换接纳或退回。这是未迁移的核心模板仍保留的能力；已迁移到顶层 `tasks:` 的模板把候选与结果放在任务输入/阶段结果中，不调用 `state.propose`。既有的独立候选列表仍按原配置运行。见[材料内提案](material-proposals.md)。

实际计算或检索工具确实需要读取／保存状态时，再使用 `context.state.call(name, arguments)`；异步工具使用 `await context.state.call(...)`。调用继承实际执行实例的身份、角色／实例／步骤权限和选材限制。写入使用框架分配的稳定操作 ID；只有 `committed` 才形成正式结果，未知回执不能当作失败再造一个新操作。 原生工具写入遇到已登记的附件等待时，文件恢复后应重送原调用 ID。仅在原始操作仍在、回执指明同一操作尚待附件且当前授权一致时，框架才续办这次写入。

工具结果中的“正确”或“已审核”文字不会授予身份或写权。谁能新增候选、谁能写事实、谁能修改状态由普通权限配置落实；是否应科学采纳由审核角色判断。通用引用校验不能证明候选与结果对应，也不能证明文献或计算支持论断。来自工具的证据仍需遵循科研流程。

实例必须先通过模型、执行来源和能力准入，获得当前轮次的执行授权，随后才开始科研及工具调用。工具不能用参数自报型号或角色获取资格；详见 [执行准入](execution-admission.md)。

已迁移任务模板通过顶层 `tasks:` 编译任务合同，任务由 `task.delegate` 或受权任务命令创建，运行器按 `dedicated`/`assigned`/`claimed` 调度，不使用材料触发器或 watcher。未迁移的核心模板仍由共同 `triggers` 配置和运行器完成触发派发。项目脚本不再扫描任务表、拼装整表上下文或自行启动指定数量的 worker；来源记录通过普通状态操作提交即可。被绑定任务或触发实例调用的工具继续继承同一记录与字段限制，不能借脚本读取其它来源记录或未授权字段。最小配置见 [任务与事件触发](triggers.md) 与 [任务中心](task-center.md)。

## 3. 参考案例保留什么工具

参考案例的状态和科研流程均由 YAML、角色、任务和提示词表达，`deployment.extensions` 均为空。

| 配置 | 原生状态和配置承担 | 保留普通工具及原因 |
| --- | --- | --- |
| Danus | 任务协作（research/helper/review_fact/review_definition/recheck）、已验证事实图、accepted 词表、共享记忆、任务结果中的报告、project_status 完成 | 可选外部定理检索：需要真实 HTTP |
| Pharos | 任务协作（research/helper/review_* /recheck）、已验证事实图、路线板、研究指导、逐轮报告与九节检查点 | 可选外部定理检索（需要真实 HTTP）；worker 有界精确多项式计算（`polynomial_probe.py`） |
| Xean | 任务协作（exploration、review_source、review_correctness、review_requirements、blind_review 三阶段）、笔记、事实、普通 proposals/review_feedback、checks、proofs、search_runs 完成 | 无 |
| Virtual Lab | 任务协作（4 类发言任务）、会议、发言、来源、检索、总结与 `lab_status` 完成 | 可选 PMC 检索：需要访问外部文献数据库 |
| STORM | 任务协作（11 类研究任务）、来源、结果、检索、文章、反馈与 `campaign` 完成 | 可选 SearXNG 检索：需要访问外部搜索服务 |
| SciAgents | 任务协作（6 类阶段任务）、图谱、路径、来源、假说、报告与 `campaign` 完成 | 无 |
| Aletheia | 任务协作（generate/revise/verify）、题面、候选、审查、解答与未解决归档 | SearXNG 搜索和按版本读取 arXiv HTML 正文 |
| 大型程序开发 | 任务协作（product/analyst/architect/developer/integrator）、讨论板、共享文件、检查、问答、交付物与 `delivery` 完成 | 本机 Git 版本与合并（`git_version`）、容器内真实构建测试（`build_test`）、部分岗位可选的 `searxng_search` |
| 短片制作 | 任务协作（writer/artist/editor）、讨论板、共享文件、分镜资产、剪辑版本、文字计划与 `delivery` 完成 | Pillow 分镜绘制（`draw_frame`）、FFmpeg 合成（`render_movie`）、可选 OpenRouter 图像/视频生成（`generate_frame`/`select_frame`/`request_shot`/`collect_shot`） |
| 舆情分析 | 任务协作（news/media/insight/reporter）、讨论板、来源、引擎报告、最终报告、共享文件与 `delivery` 完成 | `searxng_search`/`news_search`/`media_search` 外部检索、`search_corpus` 本地语料、`classify_sentiment` 情绪模型、`export_report` HTML/PDF 排版 |
| `paper-simplification` | 任务协作（`paper_simplification` 的 `simplify ↔ review` 两阶段）、稿件版本与 `tasks` 完成 | `searxng_search` 外部文献检索与 `read_arxiv` 按版本读取 arXiv HTML |
| `paper-handoffs` | 任务协作（`simplify_manuscript`/`review_manuscript` 两级交接与稿件版本钉住）、`tasks` 完成 | `searxng_search` 外部文献检索与 `read_arxiv` 按版本读取 arXiv HTML |

外部检索工具返回结构化结果；角色负责将所需证据写入原生来源材料。没有独立的文献缓存、来源数据库、图管理器、消息构造服务或科学调度器。普通状态引用保证目标存在和授权，引用内容是否支持论断仍需科研角色审查。

保留脚本须具体写明其不可由状态/角色配置完成的操作、输入输出、依赖与失败语义。确定性科学算法只有在任务确实需要、且原生查询或已有工具不足时才引入最小实现；不得附带迁入上游状态层。

通用扩展接口仍可用于确需外部集成的已有项目，但它不是科研配置的默认制作方式。不能用“还原消息序列”“固定步骤”或“整理证据”作为引入扩展的充分理由。

## 4. 快照、更新和网络

运行器从不可变配置快照加载显式入口。整个 `tools/scripts/` 的代码与数据都参与实现摘要；同名函数依赖的辅助模块变了，也会得到新版本。相对 import 使用独立命名空间，避免两个项目之间串用模块。缓存中的源码和配套文件会校验；普通归档 `assets/upstream/*.py` 不会因为存在于项目中就执行。

普通工具脚本在后续轮次解析工具集时使用新快照，已准备/运行的轮次保留原绑定。同一个调用 ID 不能用新代码重放旧调用。工具说明、脚本、原文与来源清单都随共同配置分发，单机和网络节点使用相同加载路径。

普通工具的本机副本位于节点私有目录的 `script-cache/`。同一版本的线程、协程和 spawn 子进程共用资源目录。注册器、已准备的工具集或正在执行的调用仍持有版本时，延迟导入和相邻文件读取继续使用该版本。最后一个使用者释放后，加载器移除该版本的模块登记和缓存目录。独立进程异常退出会由操作系统释放文件锁。之后加载受管版本时，加载器先逐个确认哪些版本已无人使用，再统一查找这些版本遗留的暂存目录。同一进程按分钟复用最近的扫描结果。缓存根可留下一个零字节的协调文件 `.usage`。

注册器启动本地子进程时传入入口、版本目录和校验信息。子进程先核对文件名与长度，再分块读取资源并核对整个版本的内容摘要，Python 从通过校验的源码字节加载。已有副本内容不符会返回 `script_cache_changed`。若整个版本目录已被移除，注册器可使用原绑定携带的配置字节重建。本轮已准备的旧工具在配置切换后仍使用原版本。

子进程创建后，主节点再次核查当前执行权限，再允许进入工具函数。最终结果按输出 schema 规范化后以 UTF-8 JSON 计量，上限为 1 MiB。进程工具在发送前执行此检查，主节点收到结果后仍按原规则校验。超限错误保留已经确认的状态操作回执。

取消进程工具时，尚未开始的启动或管道操作会从队列中撤销。节点等待已经开始的启动操作交回所有权，然后在事件循环中检查子进程是否退出并回收它。进程收到终止请求后若仍存活，约一秒后强制终止。管道句柄在已开始的读写结束后关闭。

工具异常也会形成可重读的失败回执。错误码、消息和附加详情都符合 JSON 格式及大小要求时会完整保存。若只有详情不符合要求，则保存错误码和消息。可用同一调用 ID 读取已存的失败回执。

工具注册器开始关闭后，新调用返回 `tool_registry_closed`。正在等待前置检查的调用在恢复时再次检查关闭状态。已登记调用按正常的取消和排空流程结束，保留原调用与已确认的效果回执。

直接调用 Python 底层接口取得原生模块或原生函数，以及通过该接口安装的长期协议扩展，沿用 Python 的进程级导入生命周期。已有的无占用标记缓存也保留在原处。自动回收仅清理加载器能确认无人使用的受管版本。

长期运行的协议对象可能持有自己的协调状态。因此，已经启用 `deployment.extensions` 脚本入口的项目，更换该脚本包需要重启项目；程序明确返回 `restart_required`，不会显示新版本却继续悄悄执行旧代码。角色数量、权限、提示词等正常配置仍按原可控边界更新。这个规则与只含普通工具的脚本热更新不同。

网页配置编辑器允许编辑 `tools/scripts/*.py`，仍拒绝把任意 `assets/*.py` 当作可执行编辑入口。显式声明的项目脚本是受信任 Python 代码；统一状态权限约束它通过状态接口的访问，并不构成 Python 或操作系统沙箱。

## 5. 配置包与安装包的关系

`cordate-profiles` 仅提供模板发现与分发，不提供科研策略或旧数据管理器的兼容实现。案例的编辑入口是 `examples/<案例>/`，安装包里的模板是逐字镜像。原生案例直接读取 YAML 和提示词；需要脚本的案例只加载显式声明的配置内入口。运行已经复制出的配置不依赖 profiles 包里的科研业务模块。

内置数值示例 `estimate_pi` 也已经迁入 `examples/research/tools/scripts/numerical.py`，通过同样的普通脚本入口加载。框架启动程序不再硬编码注册这个数值函数。

验证包括真实工具调用、脚本快照隔离、相对导入、独立进程、状态权限及科研配置端到端流程；结果见 [验证报告](verification.md)。

重复解析同一份不可变配置时会复用已计算的脚本摘要。绑定按课题目录、脚本引用、代码摘要和执行方式区分。配置迁到另一目录后，新轮次从新目录绑定，已准备的轮次继续持有原绑定。可变的脚本输入仍会重新计算摘要。
