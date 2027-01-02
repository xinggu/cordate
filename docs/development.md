# 开发与扩展

## 代码入口

| 路径 | 内容 |
| --- | --- |
| `src/cordate/app.py` | 一个本地项目 Node 的装配、启动、热更新、关闭 |
| `src/cordate/config/` | 配置加载、有效配置、共同发布与本地合并 |
| `src/cordate/runtime/` | 常驻/触发实例、名额承接、执行生命周期、flow、预算与恢复 |
| `src/cordate/state/` | SQLite、统一状态接口、读写权限、触发发生项、执行准入与控制提交 |
| `src/cordate/tools/` | 通用配置脚本加载、工具绑定、执行环境、结果/副作用证据 |
| `src/cordate/network/` | 连接、身份、发布包、成员、严格提交与同步 |
| `src/cordate/web/` | 受保护 HTTP/MCP 与无前端构建依赖的网页 |
| `src/cordate/host.py` | 可单独使用的可信宿主 SDK、stdio MCP 代理 |
| `executors/src/cordate_executors/` | 四种可选执行端、OpenAI OAuth 与驱动器 |
| `profiles/src/cordate_profiles/` | 模板发现与分发，wheel 内配置模板 |
| `examples/<案例>/tools/scripts/` | 确有必要的普通科研工具；不放状态或阶段控制器 |
| `tests/` | 单元、真实 SQLite/进程、HTTP/MCP、iroh 集成测试 |
| `assets/brand/` | 正式横向标志、方形图标、白底预览与使用说明 |
| `plugins/cordate-workbench/assets/` | 随插件分发的方形图标 |

状态和运行器不依赖网页，不需启动 FastAPI 才能做本地 Python 研究实验。`Node` 提供 async context manager。自定义装配可直接使用 `ProjectConfig`、`SQLiteStore`、`StateService`、`ToolRegistry` 与 `Runtime`。

## 源配置与运行视图

用户配置的实际约定见 [配置入门](configuration.md)。加载器保持一套严格语法，材料/角色/flow 标识由文件名生成，默认值与私有分区等派生信息在内部补齐。`ProjectConfig.raw`、`characters`、`states`、`flows` 等是规范化运行视图，不能直接序列化回用户文件。

编辑、初始化、加入和共同发布需调用 `config.source_document(relative)`，取得该不可变快照中已验证的原始 YAML 或工具 frontmatter，再仅修改需要变化的字段。这个 API 不包含运行时自动添加的 `id`、参与方式、私有清单或默认值；提示词和资产继续从同一快照读取。新增内部规范化字段时检查发布/导出路径，避免把内部表示变成第二套公开配置。

`deployment.defaults` 只有 `model`、`executor`。有效选择顺序是步骤、组、角色、部署默认值；没有明确执行端且只有一个定义时可自动选用它，模型不能猜测。权限始终取交集，有限额度取最严格值，不能用通用深合并代替这些规则。显式空权限等拒绝设置必须保留。

## 统一状态接口

九个接口为 `state.describe/get/query/append/propose/set_status/replace/invalidate/export`。调用身份由装配层绑定，参数不能传 `principal`、role 或任意文件路径来提升权限。先审后入的候选直接保存在目标材料，使用 propose 权限和 state.propose，同 ID 晋升由 state.set_status 完成；普通科研请求或多阶段检查可继续用 list。

```python
from cordate.app import Node

async def inspect(project_directory):
    async with Node(project_directory, auto_drive=False) as node:
        # 这里是可信管理员的库调用，不是暴露给模型的工具代码。
        page = await node.state.call("state.query", {"material": "facts", "limit": 20}, node.operator())
        return page
```

材料权限为 `read`、`write` 和 `propose`；propose 不授予正式写入或自审权。读权限可限制记录、字段和导出；写权限按动作、记录、字段及状态转换收窄。研究者对候选列表拥有 append，不因此获得事实图写权或候选 accepted 转换。角色、组、实例、步骤限制取交集，空权限对象是全拒绝。

`records: bound_record` 仅允许读取或更新当前可信执行准入中绑定的那条来源记录。模型不能传入一个 task_ref 改绑；节点、角色、实例、执行必须一致且执行未结束。角色与实例范围、字段范围继续取交集。这是通用记录权限，适用于任务、审核、消息和研究事件。触发实例的来源材料还受内部单记录边界约束，角色上限的 `all` 不会绕过该边界。

公共只读 `author` 包含可信 `kind`、`id`、`role_id`、`node_id`，由状态层从 Principal 产生；entry 不接受调用者自填 author。`own_authored` 按真实原作者限定记录；审核反馈通过普通引用或候选的 status_note 定位。作者信息供科研流程核验来源，不赋予额外写权。

状态转换可以在 YAML 中要求说明或证据，使用状态层已有的通用约束：

```yaml
status_requirements:
  done:
    evidence_refs: true
  cancelled:
    reason: true
```

键必须属于本材料的 status_values，约束只接受布尔值。set_status 时检查必需项，证据引用再按普通存在性和读取权限校验；这不证明证据在科学意义上充分。科研规则仍由角色负责，无需为每个案例另写完成判定服务。

状态写返回 `committed/rejected/unknown` 和原操作身份；只有 committed 才形成正式材料。`state.replace` 在一个事务内作废原记录并新建，研究正文通常追加不可变。共享材料不引用实例私有记录，网络不会复制私有集合。

查询单个 record_ref 字段时使用显式 eq，例如 `{"filter":{"domain.task_ref":{"eq":{"material":"tasks","id":"实际ID"}}}}`；引用数组使用 contains。不要直接把 `{material,id}` 放在筛选字段下，它会被解释为查询运算符映射。取消或作废的旧任务应从有效任务筛选中排除。

完整参数见 [统一接口](state-api.md)，授权见 [状态权限](permissions.md)。旧第三类权限、旧专用工具、特殊材料标记和写入参数均直接拒绝，不转换、不别名映射。

## 执行前准入

可信驱动器在派发科研调用前调用执行端的 `preflight(model)`；返回通用 capabilities 和 `model_admission: {model, source, selection}`。`selection` 是 `provider_catalog`、`pinned_backend` 或 `registered_host`，说明本次预检依据，不能填入模型生成的文字。

Runtime 在准备执行时校验有效模式、工具、会话能力及模型准入。共享 admit 在占用任务、角色槽位和预算之前再次检查角色共同名单，并保存该模型与来源绑定。取得已确认授权后，starting 只允许一次真实启动。热更、准备重试和恢复重检原授权；完成后的响应不承担首次准入职责。

下一轮交付的操作员消息按节点和实例查找待交付记录，投递回执在实际启动时与执行记录一起提交。本机索引随原消息或回执的写入、撤销及检查点启用在同一事务中更新。升级时根据已有消息与本机回执构建索引，共享检查点仍传输原消息记录。排序继续沿用确认操作的登记顺序。

角色引用 `model_policy`，共同 `model_policies` 要求非空 `allowed_model_ids`，可选非空 `allowed_sources`。详细来源格式和信任边界见 [执行前准入](execution-admission.md)。准入只确认获准调用路径和后端能力，不证明数学结论或不诚信节点的实际执行。

## 通用触发

本节说明未迁移核心模板仍使用的材料触发路径。已迁移模板使用 `agents.yaml` 顶层 `tasks:` 与共享 `tasks` 材料：任务类型、输入/结果/outcomes 合同、阶段、派发方式与优先级随共同配置发布，任务由 `task.delegate` 或受权任务命令创建，运行器按 `dedicated`/`assigned`/`claimed` 调度，并由 `task.reply` 校验阶段结果与证据；不使用 `triggers`、`task_completion` 或系统 `goal`。详见 [任务中心](task-center.md)。

未迁移模板的共同 `triggers` 只声明 `material`、可选 `where` 与 `roles`。同一已确认记录进入匹配条件时产生一次发生项，数量固定为该次角色快照；匹配持续、重复同步和重启不产生重复名额。发生项与来源变更使用同一确定性状态事务，恢复补齐与名额承接也使用共同控制通道，不依赖一个内存事件回调或额外队列。

实例组的 `count` 与 `max_concurrent` 二选一，分别表示本机常驻数量和触发承接容量。同角色可有多组部署，不在共同触发规则中引用本机组 ID。角色 `activation` 已删除；任务完成使用现有 `task_completion`，其中 material 与 writer_roles 可省略，status_in 必须明确。

准备执行时只构造来源单条记录的有效权限投影；不使用 operator 的内部扫描结果替模型注入输入，也不复制整份任务表。首次承接检查读取资格；后续 flow 步骤明确排除源记录时仅提供触发引用，不回填被选材排除的正文。初始来源匹配条件不控制已承接实例的结束，角色自己的完成条件与生命周期继续生效。完整配置及语义见 [triggers.md](triggers.md)。

## 添加一个配置内工具

在项目 `tools/*.md` 声明工具，在 `tools/scripts/*.py` 提供实现。例如：

```yaml
implementation: script:tools/scripts/math_tools.py:square
```

```python
def square(arguments, context):
    context.checkpoint()
    return {"value": arguments["x"] ** 2}
```

完整声明还必须提供说明、输入和输出 schema。调用名默认使用 Markdown 文件名，线程执行也是默认值；需要 `custom.<文件名>` 调用名时才显式填写 `id`。同步函数可用 `thread` 或 `process`，异步函数使用 `async`。辅助模块及配套数据放在同一脚本目录，依赖写在 `tools/requirements.txt`。模板中的数值示例也按这套方式运行，无需修改 Node 装配代码。

省略实例组 `tools` 不额外收窄可用工具，空列表不给工具。`required_tools` 不可用时阻止本轮启动。工具 ID 与 Markdown 文件名对应，也支持 `custom.<文件名>`；`state.*` 是保留空间。`ends_round: true` 表示该工具首次成功提交后结束本轮，要求执行端的 `end_on_tool` 能力和新会话。

通过 `context.state.call()` 访问统一状态，继承真实执行者的权限。独立进程仍通过父进程状态 RPC。现有 `register_implementation(name, handler, version, execution)` 作为手动集成接口保留；科研案例不再靠往中央模块添加专用函数。

脚本入口、完整示例、版本快照和更新边界见 [配置自带科研工具](project-tools.md)。

## 可靠调用

`call_id` 由可信桥从原供应商调用生成；更换传输不能把未知写入当新调用。工具代码通过 `context.state.call()` 产生的效果获得稳定 operation ID。每次状态访问重新检查当前权限、选材与项目状态。返回结果前再次检查授权，权限收紧后旧结果也不会继续交给模型。

已确认执行结束后会清理大工具结果正文，保留必要去重证据。未知调用不重启 handler；只有原回执能确定其已提交/拒绝状态。若使用自定义数据库/消息服务，必须保持这些契约，不能只替换函数名。

## 通用扩展接口（不作为科研案例默认方案）

新科研案例应先遵守 [适配规范](profile-adaptation.md)，使用状态、角色、任务和 flow。当前参考案例均不使用运行扩展；旧科研控制器包装和仅供它们使用的 Profile 辅助类已删除。已有外部集成确有必要时，技术上仍可在 `deployment.extensions` 声明通用脚本入口，例如 `script:tools/scripts/integration.py:install`。安装包也可通过 `cordate.templates` 提供模板，通过 `cordate.extensions` 提供显式 entry point。节点只加载选中的入口；不会执行未声明的原文归档。长期协议对象及其脚本包更换需要重启；普通直接声明的工具脚本在新轮次使用新快照。

扩展在节点启动时注册可信工具，并实现两个异步钩子：`prompt(spec, instance, resolved)` 构造每轮需要的上下文，`reconcile()` 从统一状态和真实 worker 终局推进项目业务。prompt 可以追加文本，或返回严格的 `{"system": str, "user": str}` 以保留原消息层级；后者要求执行端声明 `separate_system_prompt`。这不是任意修改执行规范或权限的通道。

需要原始多消息结构时，prompt 也可返回严格的 `{"system": str, "messages": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}`。数组非空，每项只允许 user/assistant 与文本 content；不能注入 system/developer 消息或执行参数。后端还须声明 `conversation_messages`，执行必须 `session: new`。核心保留原序列，将绑定任务、用户消息及其他追加上下文作为末尾 user 消息，执行真实结束后清理临时大正文。案例若存会议记录，要使用自己的状态材料和真实调用者 ACL，不能借控制器权限扩大研究角色可见范围。

参考科研案例全部直接使用状态配置与模型角色，不加载科研扩展或隐藏 service 角色。原文归档保持不变，实际工作说明适配当前接口。未来发现能力缺口时先判断能否由字段、引用、权限、任务触发或 flow 表达；确需代码时实现最小的通用能力或普通科研工具。上游 UI、消息拼装和数据类不构成移植理由。

## 文件产物

不属于状态的文献、数值脚本、数据和报告由各节点按任务自行保存在本地目录，不由一个额外目录映射字段管理或同步。底层状态数据库与内容文件默认位于 `.cordate/data`，需要调整时使用 `deployment.state_directory`。把文件纳入共享状态需要可信上传内容，得到 `{sha256,size,mime_type}`，再写含 `content_ref` 的允许 file 记录。不要向模型暴露任意本地路径。

网页操作员可 `POST /api/content` 上传最多 4 MiB；更大内容可用 Python `state.import_content_stream(stream, mime_type, principal)`，它逐块读取。上传本身不共享，只有共享材料正式引用后才同步。

节点启动和关闭串行执行。同一对象重新启动会恢复配置监控；关闭时先停止执行端及工具，再取消导出、等待正在读取的导入退出，最后关闭数据库并释放课题锁和状态目录锁。关闭请求被取消也会等清理结束，清理异常会继续释放其它资源后再报告。两个课题根目录不能同时使用同一状态目录。

上传和导出先写入内容目录下的 `.staging`，完成后再原子移到按摘要命名的正式路径。节点取得独占锁后，只在暂存目录清除符合 `upload_<32 位十六进制编号>`、`export_<32 位十六进制编号>` 的普通文件。升级时会额外检查一次旧内容目录，遇到未能清除的旧临时文件会在下次启动重试。仅上述保留名称的普通文件参与回收，目录和符号链接保留。可信代码应通过持有课题所有权的节点导入内容。

启动还会立即作废崩溃留下的未发布查询构建，已发布游标保留原有有效期。配置校验报错时仍进行缓存维护；维护异常通过 `maintenance_error` 与事件单独报告，不冒充配置错误。关闭或取消启动时，数据库维护工作真正退出后才释放课题、状态目录与端点身份锁。

空闲维护在约 100 毫秒的循环预算内分批清理、归还 SQLite 空闲页。WAL 已为空也会继续回收剩余空闲页，不依赖下一次科研写入。单节点持续写入时，只在确有空闲页的情况下每 30 秒尝试一次。每轮先被动回写 WAL，再在同一预算内至多移动 512 页，发现前台操作正在使用数据库时让步。已建立联网协议头的节点沿用安静期回收。存在阻止检查点的读取事务时先让步，不通过不断移动页面来扩张 WAL。新数据库启用增量回收；既有数据库在确需启动压缩、且磁盘空间充足时一并转换。启动维护在后台执行，压缩不占用其它节点的事件循环。

节点 HTTP 接口按实际接收的字节数限制正文，总上限为 4 MiB，包含 GET 请求携带的正文。传输边界不预先缓存整份请求；受保护接口先鉴权，再按需解析正文。超过上限立即返回 413 并停止读取后续块，声明长度异常也不会进入大整数解析。图谱分页游标在鉴权后校验形状和方向标记，不能通过 GET 正文绕过大小限制。

`POST /api/state/export` 生成当前权限下的 JSON 导出引用；`GET /api/exports/{sha256}` 重新检查权限和材料是否变化再下载。内容文件使用 `GET /api/content/{material}/{record_id}`，不会按任意 SHA 或路径直接下载私有文件。当前导出格式为 JSON；没有冒充已经支持 PDF/Office 排版导出。

## 构建与测试

```bash
python -m pip install -e '.[all]'
python -m pip install -e ./executors
python -m pip install -e ./profiles
python scripts/sync_reference_templates.py
python scripts/run_tests.py
python -m build --wheel --outdir dist .
python -m build --wheel --outdir dist ./executors
python -m build --wheel --outdir dist ./profiles
python scripts/package_source.py
```

`requirements-tested.txt` 记录这次关键依赖实际验证版本，不是所有操作系统的离线 wheel 仓库。iroh 被精确锁定，升级时应一并核验 Python binding、传输选项和实际网络互通。

`scripts/package_source.py` 同时收录项目品牌图片和插件图片。修改品牌资产时，同步更新插件内图标副本及插件版本；具体文件和引用见[品牌资产说明](../assets/brand/README.md)。

外部 CLI/账户不包含在源码包中。自动化测试不会隐式登录、发送付费模型请求或向第三方发送研究材料。依赖可用时，网络测试在本机启动真实 iroh 端点，测试数据为合成内容。运行 `scripts/run_tests.py --report <文件>` 可查看本次实际通过和跳过的项目。不同环境和历史版本的验收记录见[验证报告](verification.md)。
