# 统一状态接口

智能体通过同一组状态工具处理科研材料。单机使用本地提交器，分布式使用网络确认通道；工具参数不包含节点地址、数据库连接或同步指令。启动与重新上线时，由节点完成连接、配置验证、状态追赶及恢复，状态服务 ready 后才允许科研执行。

权限见 [permissions.md](permissions.md)，启动前资格检查见 [execution-admission.md](execution-admission.md)。可调用参数以 `tools/builtins.py` 和 `state/api.py` 为准。

## 1. 状态工具

| 工具 | 必填参数 | 主要可选参数 | 所需权限 |
| --- | --- | --- | --- |
| `state.describe` | 无 | `material` | 阅读；显式允许时向写入者披露最小 schema |
| `state.get` | `material`，本材料未绑定时还需 `id` | `fields`、`include_revision`、`board_version` | `read`，读取编辑用修订号还需该记录的 `replace` 或 `update` 权限 |
| `state.board` | `material, id, operation` | `domain, title, reason, expected_version` | 留言板的 `edit_own` 或 `manage_topics` |
| `state.query` | `material` | `filter`, `fields`, `limit`, `cursor`, `include_void`, `sort`, `relation`, `thread_ref` | `read` |
| `state.update` | `material`, `fields` | `id`（绑定任务可省略）、`expected_revision` | 普通列表显式授予 `write.actions: [update]` 并限定字段 |
| `state.append` | `material`, `entry` | 无 | `write.actions: append` |
| `state.propose` | `material`, `entry` | 原 ID 重提时传 `id`、`expected_revision` | `propose` |
| `state.set_status` | `material`, `id`, `status` | `reason`, `evidence_refs`, `expected_status`, `expected_revision` | `write.actions: set_status` |
| `state.replace` | `material`, `id`，以及 `replacement` 或 `patch` 之一 | `reason`、`expected_revision` | `write.actions: replace` |
| `state.invalidate` | `material`, `id` | `reason`, `evidence_refs` | `write.actions: invalidate` |
| `state.export` | `material` | `selection`, `fields`, `format: json` | `read` 且 `allow_export: true` |

`query` 同时接受 `where` 表示筛选、`order_by` 表示排序；同时给出两种名称时内容必须一致。材料内提案的通过、退回由 `set_status` 完成。见[可运行的配置与调用示例](material-proposals.md)。

身份、角色、执行 ID、模型资格和私有 owner 均由可信接入层绑定。调用参数不能传入这些字段以提升权限。

### 常用业务查询

使用同一个 `state.query`。省略 `view` 查询当前记录；`history` 返回本节点已确认的状态操作；`pending` 返回当前仍未关闭的触发名额。业务字段名可直接用于 `filter`、`fields` 和排序，返回的业务值位于 `domain`。同名冲突时使用 `domain.字段名`。指定 `fields` 时只返回要求且获准的内容。配置工具里先显示用途，参数和完整接口可逐项展开。

| 目的 | 参数示例 |
| --- | --- |
| 最近由简化员创建的十份送审 | `{"material":"审核沟通","filter":{"author.role_id":"简化员"},"order_by":"-created_at","limit":10,"fields":["id","送审文件"]}` |
| 最近更新记录 | `{"material":"审核沟通","order_by":"-updated_at","limit":10}`。新提交还可按 `updated_by.role_id` 筛选最近更新者。 |
| 过去七天审核员给过的退修意见 | `{"material":"审核沟通","view":"history","filter":{"actor.role_id":"审核员","审核结论":"退修","time":{"within_days":7}},"fields":["id","time","审核意见"]}` |
| 审核员尚未完成的送审 | `{"material":"审核沟通","view":"pending","filter":{"role":"审核员"},"fields":["id","role","instance","送审文件"]}` |

历史列出成功提交时的操作类型、可信操作者和时间，业务部分是该次写入的可见字段。后来的归档或改稿不会改写过去的裁决。旧方案通过 `set_status` 作出的裁决可按 `status` 筛选，意见在 `reason`。查询指定实例用 `actor.id`；还可加 `actor.node_id`。替换涉及旧稿和新稿，同一操作可以关联两条记录。待办按发生项、角色和名额序号分别返回。已承接的行包含实例和节点，运行器确认名额结束后移出。查询待办不会领取名额。

`within_days` 接受正整数，按首次查询时刻向前计算连续的 24 小时。历史默认按操作时间倒序，待办按提交时间正序。时钟字段不可读时使用发生编号排序。历史默认也包含当前仍获准读取的作废或被替换记录；指定 `include_void: false` 可只看有效记录。待办始终核对来源和名额。在历史和待办中，分页固定初次匹配的身份，再次读取时复核可见性及待办是否仍未完成。游标仅用于翻页，完成任务仍以运行器的回执为准。数据、筛选、排序和历史引用均受当前读取授权、字段与绑定任务限制。图谱、列表和留言板的「筛选与历史」可直接执行这些查询。

### 普通列表的原记录更新

`state.update` 只更改指定业务字段，保留记录编号和原创建者。必须有显式的 `update` 动作，普通的追加或替换权限不包含它。绑定当前任务时可直接提交 `{"material":"审核沟通","fields":{"审核结论":"退修","审核意见":"补充引理 2 的证明"}}`。可先 `state.get(include_revision=true)`，再用 `expected_revision` 防止旧意见覆盖新写入。字段可用 `requires: [审核意见]` 声明依赖；必要字段与取值一起原子校验。图上的正式事实、原生提案、文件和留言编辑继续沿用各自的版本及审核协议。

未迁移模板的任务与事件触发不会增加新的模型工具。触发规则在总配置中声明，来源记录仍使用普通 `append/set_status/replace` 等动作产生或更新；触发发生项和名额由可信底层维护，见 [triggers.md](triggers.md)。已迁移任务模板使用顶层 `tasks:`：`task.delegate` 创建任务、`task.reply` 提交阶段结果，`tasks` 材料不接受普通 `state.append/update/set_status/replace/invalidate` 绕过合同，见 [任务中心](task-center.md)。

新增普通记录时可直接写业务字段，例如 `{"material":"notes","entry":{"body":"实验观察"}}`。既有 `entry.domain` 和替换时的 `replacement.domain` 仍然有效。与系统字段同名时用 `domain` 明确指定业务字段。模型应核对写入回执的 `status` 为 `committed`，后续引用使用回执中的实际记录编号。

## 2. 材料和记录

`states/<id>.yaml` 定义材料名称、结构、范围、业务字段和说明。支持 `graph`、`list`、`message_board`、`document` 和共享目录 `folder`。列表、消息板和文档可通过 `record_types` 使用受控文件记录。

| 内容 | 保存位置 |
| --- | --- |
| 网页图关系字段（可选） | 材料定义的 `graph_links`，describe 只返回可读字段及方向 |
| 稳定 ID、类型、有效性、原始作者、创建时间 | 框架维护的顶层元数据 |
| 命题、证明、任务、会议、来源、报告等项目字段 | `domain` |
| 项目定义的当前处理状态 | `status` |
| 当前状态的理由、证据及可信更新者 | `status_note` |
| 图边端点和关系名 | `relation: {from, to, type}` |
| 消息主题或回复 | 首帖可填 `topic_title`（1 至 240 字），回帖用 `thread_ref` 指定主题，用 `reply_to` 指定回复对象 |
| 不可变文件内容 | 受控的 `content_ref` |

普通列表条目的输入示例：

```json
{
  "material": "proposals",
  "entry": {
    "domain": {
      "target_material": "facts",
      "action": "append",
      "candidate": {
        "record_type": "node",
        "domain": {"statement": "2+2=4", "support_refs": []}
      }
    }
  }
}
```

这是 `examples/research` 的业务约定。核心不知道该条目叫“提案”；它按列表 schema 检查数据和写入权限。候选 object 内的字段在真正写入目标材料时才按目标 schema 校验。

通用引用形状为 `{"material":"facts","id":"实际记录ID"}`。只有声明为 `record_ref` 或引用数组的业务字段才执行结构化引用校验；普通文本或任意 object 中提及 ID 不触发额外科研逻辑。共享记录不能引用实例私有记录。引用必须存在且对当前身份可读，其有效性不证明科学论述正确。

## 3. 描述和读取

`describe` 返回当前获准字段、状态值和操作。没有阅读权时，材料须显式配置 `disclose_submission_schema: true`，才向获准写入者披露必要字段定义；不会因此返回现有内容。 新增的 `submission_domain_fields` 按 `write`、`propose` 分列可披露的提交字段。正式写入的字段说明沿用材料的显式披露开关；支持原生提案的材料可向获准提交者说明提案字段。选材步骤继续裁剪所披露的字段。工具名单、记录绑定和实际提交校验仍独立生效。

提案材料的 `query` 默认只返回正式记录。要查询可读候选，使用 `where: {record_state: proposal}`、`{record_state: {eq: proposal}}`，或在 `record_state.in` 列表中明确加入 `proposal`。查询会继续核对提交者身份与审核绑定。原生提案触发允许审核者读取同材料中的正式前提。

`get` 返回一条当前可读记录，并按权限裁剪字段。不可见与不存在使用统一错误，不能通过猜 ID 获得正文。

组合计数等精确整数可以写入 `integer` 或 `number` 字段。通过 JSON 传输时，请直接使用十进制整数，例如 `9007199254740993`。查询按数值排序时会区分只差 1 的大整数，翻页沿用同一排序。带小数点或指数的 JSON 数值按有限浮点数处理。外部客户端也需要保留整数字面值的精度。工作台的材料详情和原始 JSON 精确显示大整数，留言表单支持精确输入。

`records: bound_record` 表示执行授权绑定的那一条记录。触发实例对来源材料还受单记录限制，因此 `query` 不会因不填写 ID 就返回其它任务；初始触发输入使用相同的权限投影。额外材料、引用目标和字段仍需独立授权。

`query` 在调用者可读的字段上筛选，支持 `eq/ne/in/contains/lt/lte/gt/gte/exists`。例如，查找整条引用时可写成下面的条件。

```json
{
  "material": "facts",
  "filter": {
    "domain.proposal_ref": {
      "eq": {"material": "proposals", "id": "当前候选ID"}
    }
  },
  "limit": 20
}
```

引用数组使用 `contains`。直接把 `{material,id}` 放到筛选字段下会被解释为运算符映射。

数值筛选按数值比较，所以 `1` 与 `1.0` 相等，`true` 只与布尔值匹配。对象或数组中的元素也遵循这个规则。范围条件可以比较同类文本、数值、布尔值和可逐项比较的数组。`in` 通常接收候选数组，`contains` 可检查数组元素、文本子串或对象键。

未填字段可用 `{"domain.observation.count":{"exists":false}}` 查找。显式写入 JSON `null` 的字段可用 `{"domain.observation.count":{"eq":null}}` 查找。在可读记录中缺失的路径只满足 `exists:false`。`exists` 的参数须为布尔值，未识别的运算符即使在空材料上也会返回 `invalid_query`。

默认查询排除已作废记录。分页游标绑定查询快照、调用身份和授权，不能转给另一实例使用。图查询支持受限深度和候选数量，结果仍受端点、关系和字段权限约束。模型工具 schema 将单页限制为 200 条；直接调用底层 StateService 时单页上限为 1,000 条。两条路径均按权限过滤，大集合应分页读取。用同一游标和相同页长重试会返回相同的下一页游标。过期游标和缓存页由后台分批清理。

首次查询按权限和排序固定后续记录的顺序。已确认记录只登记版本引用，同一记录随后被修改或删除时，持有该版本的游标共用一份旧正文。最后一个引用过期后回收旧版本。尚未确认的本地追加直接保存查询当时的内容。选择导出一组具体 ID 时，存储按材料和记录所有者分批查主键，导出仍逐条检查权限。

首次分页仍需确定完整的匹配结果集，后台只读快照承担扫描。版本登记每批最多 64 条或约 256 KiB，较大的单条记录单独处理。登记时按批核对已读版本及原始正文，相同正文复用当前版本。若登记前出现并发修改或删除，保存并复用实际读到的旧版本。首屏及后续页逐条投影字段，图遍历候选只保留 ID 和关系，选中后再取正文。`id: {eq: ...}` 与直接 ID 条件一样使用主键查找。

每个节点最多同时构建两个查询。准备中的游标不对外提供，完成后才开始计算完整的游标有效期；权限或配置变化、取消、缓存写入失败时清理未发布的缓存页。节点关闭会等查询退出和清理结束。后续页仍按当前权限读取，重试继续复用同一个下一页游标。

查询和流式导出在同一个 SQLite 只读快照内核对执行授权和绑定触发事件，并将该次核对用于扫描中的记录及引用检查。发布游标或导出结果前重新核对当前执行授权、成员权限与配置。扫描期间撤权会阻止结果发布。

同一节点进程内，分页有效期和后台清理使用单调时钟。校时前后仍可读到同一快照，翻页保留首个已发布游标的到期边界。换进程后，节点按保存的 UTC 到期时间换算剩余时长。若上次签发时间晚于新进程打开状态库时的 UTC 读数，或游标已到期，请重新查询。升级前的游标沿用已有 UTC 到期值。

后台清理在同一 SQLite 写事务内筛选并删除到期游标。最后一组游标到期后才释放对应快照，仍有效的续页继续读取原有记录版本。查询正在发布游标且持有写事务时，后台清理退让并重试。直接使用 StateService 时，状态库自行安排清理，直到没有待清理的游标。关闭状态库会先等待清理退出。

排序字段与筛选字段一样按点分隔的字面字段名解释，不接受通过方括号或引号改写 JSON 路径。引用身份不能借路径别名参与排序，避免通过顺序推断被隐藏的引用；离线追加记录的 ID 查找也使用索引。

查询一组已知记录可提交 `{"id":{"in":["记录甲","记录乙"]}}`。节点按标识查找已确认记录和允许读取的本地草稿，每个匹配记录只返回一次，再按请求的排序分页。所有显式排序字段都相等、且未指定 ID 排序时，以记录 ID 升序决定先后。这样两台节点即使按不同顺序入库，也能得到一致的并列顺序。

本机 SQLite 对照中，从 6,004 条记录中按三个已知 ID 取回材料，进入权限检查的候选从 6,004 条降到 3 条。五次查询的中位耗时从约 59 毫秒降到约 1 毫秒。

## 4. 正式写动作与提案

**提案。** 以下说明适用于声明 `proposal: {pending: pending, returned: [rejected, needs_revision]}` 的材料，主要是未迁移的核心模板或自定义配置；已迁移任务模板把候选放入任务输入，不使用 `state.propose`。`state.propose(material,entry)` 直接按目标 schema 校验候选，entry 不接受 status。记录为 proposal/pending；正式 initial_status 如 verified/accepted。作者修订自己的未晋升提案时提供 id、expected_revision=当前 proposal_revision 和完整 entry；同 ID 保留历史并重新触发审核。

审核者先保存普通报告，再 state.set_status 到正式 initial_status，附 reason/evidence_refs。带 proposal_revision 的版本检查及当前触发版本约束防止旧审核晋升新稿；晋升原子保留原正文、作者和 ID。退回状态仍是 proposal，不进入正式查询；正式记录不能回到提案流程。此工具不审查数学正确性，不自动生成报告或词表记录。


**新增。** `append` 由核心生成 ID、作者和时间，并填入材料初始状态。调用者不能填写作者、数据库 revision、记录有效性等受保护元数据。领域字段必须符合材料类型、必填项和取值约束。声明了某个终态不意味着允许直接创建该状态。事实材料可要求 `domain.proposal_ref`，该字段与其它 `record_ref` 具有相同语义。

**改变状态。** `set_status` 检查材料和角色都允许该转换，可用 `expected_status` 指定要求的旧状态。核心另行绑定内部 revision；提交时记录已变则拒绝，不能偷偷改用新的前置状态重放。

普通材料的 `state.set_status` 检查目标值、角色写权限以及理由和证据。它允许从任意当前状态写入获准的目标。调用方可传 `expected_status`，避免迟到的意见修改已由别人处理的记录。原生提案与项目目标继续检查专用流程。

`status_requirements` 可要求理由或证据引用。理由和证据保存在当前 `status_note`，新的状态转换会替换该说明，不自动累积完整历史。需要完整审查报告时可以另配普通列表。

```json
{
  "material": "proposals",
  "id": "当前候选ID",
  "status": "accepted",
  "expected_status": "pending",
  "reason": "已检查候选论证并保存正式结果",
  "evidence_refs": [{"material": "facts", "id": "已提交事实ID"}]
}
```

这次状态写与此前新增事实是两次操作。核心检查引用存在，不保证它一定是本候选产生的成果；审核者按科研规则核对。

**替换。** `replace` 在一个事务中作废原记录并创建新记录，自动保存 `replaces/replaced_by`。原内容和原作者保留，新记录拥有新 ID 和作者。普通列表可显式授权 state.update 原处更新指定字段，未晋升候选的版本修订使用 state.propose。

整条替换使用 `replacement`。局部更正可提交 `{"material":"notes","id":"已有记录ID","patch":{"domain":{"body":"更正后的观察"}}}`。提供的每个字段整体赋值，包括对象和数组。其余业务字段、图边和附件引用从当前版本复制。写权限须覆盖改动字段，复制到新记录的内容须对当前身份可见。新记录从材料初始状态开始，保留复核机会。省略 `expected_revision` 时，运行器在收到写请求后绑定当时的修订号。此前已发生的审核或进度修改会被当作当前版本。

例如原记录含 `count` 和 `coordinates: {"unit":"cm","origin":[0,0]}`。提交 `"patch":{"domain":{"count":9007199254740993}}` 会完整保留 `coordinates`。若提交 `"patch":{"domain":{"coordinates":{"unit":"m"}}}`，新版本的 `coordinates` 只含 `unit`。需要保留 `origin` 时，应将它一并写入这个对象。带附件的记录仍按当前身份核对读取资格，节点通过附件摘要和材料分区索引定位已有引用。

本机 SQLite 对照测试中，附件由另一位使用者上传，研究者通过可读记录引用它。数据库另有 12,000 条无关材料记录。只更正正文并保留附件时，在同一数据库各提交七次，耗时中位数从约 14.2 毫秒降至 0.8 毫秒。

有多人编辑同一记录时，可把检查起点提前到阅读时。先用 `state.get` 提交 `{"material":"notes","id":"已有记录ID","fields":["domain.body"],"include_revision":true}`。若读到已确认且获准替换的记录，回复会在 `record` 之外给出整数 `revision`。仅在本机暂存的草稿没有已确认修订号。

随后调用 `state.replace`，例如读取结果为第 3 版时，提交 `{"material":"notes","id":"已有记录ID","expected_revision":3,"patch":{"domain":{"body":"更正后的观察"}}}`。整条 `replacement` 也可使用这一参数。如果已经有人更新进度或替换了这版记录，系统拒绝旧编辑，保留已确认的记录。发生冲突后重新读取并核对改动，新编辑使用新的操作编号。原请求按原编号重发会得到同一张回执。

带附件的共享记录只改文字时，提交 `patch.domain` 即可。节点按原记录、修订号和附件摘要找回需要的文件，提案晋升为正式记录时也会核验沿用的附件。补回文件不会给编辑者新增附件访问权。

附件传输期间，若同一条记录的新修订已经确认，仲裁节点会撤销旧修改的文件读取或排队等待，随后按原命令、原编号和当前权限裁决。仍有编辑权的提交者会收到 `rejected` 回执，其中包含 `conflict`。其他记录即使引用相同文件，也可继续使用已经接收的前缀。修订提案时按作者读到的 `proposal_revision` 核对，已经过期的提案修订无需上传新附件。有效的返修仍使用提案版本号。

普通材料写入绑定登记时的共同配置。若配置在附件传输中完成切换，仍绑定旧版的请求会按原编号得到配置冲突回执。带原作者签名的离线追加可跨版本，仲裁端按当前材料规则校验。第三方代交时若材料已关闭离线追加，草稿保留原签名和编号，重新启用后可继续补交。

对于已登记、沿用共享附件的修改，如果排序前暂时取不到可核验的文件副本，回执为 `status: "unknown"`、`error.code: "content_not_ready"`，并在 `error.details.pending_attachment` 给出该操作编号。可使用原参数和原编号重试。仲裁节点会从上次查过的位置继续选择成员，其他成员仍有文件时即可补回。执行端重送原生工具调用时，沿用同一调用 ID，框架会核对原操作、参数和当前权限，再用已登记的修订号和后继记录编号提交。这种情况尚未形成终局回执，其他材料仍可正常提交。已经收到版本冲突的拒绝回执时，应重新读取，再判断是否提交新的更正。

材料记录带有 UTC 创建时间 `created_at`。本版写入还保存最近修改时间 `updated_at`，包含改进度、作废和替换的原记录。历史记录保留实际已有的时间。两者表示操作发起节点的挂钟读数，节点时钟偏差可能使显示顺序和修改时间早于创建时间。用记录修订和已确认的日志位置判断因果顺序。

中心化与非中心化模式使用相同的版本检查。例如一台快钟节点写入材料，另一台慢钟节点按当前修订号提交局部替换，双方都会看到新版本；快钟节点随后按旧修订号提交的修改会发生冲突。切换同步模式后仍沿用同一份签名历史。


**作废。** `invalidate` 将 `record_state` 改为 `void`，可记录原因和证据。它不物理删除，也不自动把某项命题判成假。命题“被证伪”、候选“被驳回”和记录“被作废”应分别表达。

**任务材料与任务命令。** 顶层 `tasks` 编译出的任务材料是受保护的协作记录：普通 `state.append/update/set_status/replace/invalidate/propose/board` 一律返回 `invalid_arguments`，只能通过任务动作和任务工具写入。内部状态动作包括 `state.task_create`（`task.delegate` 翻译）、`state.task_reply`（绑定执行通过 `task.reply` 翻译阶段 outcome + 阶段结果 + 理由/证据）、`state.task_set_priority`、`state.task_resume`、`state.task_cancel`；它们与其他状态写共用幂等操作、单事务提交、ACL 和引用校验。`task_reply` 校验当前阶段允许的 outcome、阶段 `result` 契约、`require_reason` / `require_evidence` / `evidence_must_be_written`，并把阶段结果、实际去向、优先级变化与状态更新原子写入同一任务记录；它不写任何业务材料。`claimed / active` 是绑定与执行派生状态，任务命令只写 `pending / waiting / suspended / completed / failed / cancelled`。证据引用中的记录必须对当前执行可读；需要证明“由本次执行写入或更新”时，核对其可信 `author.id` 或最近状态写入者实例。

## 5. 提交、重试和并发

读操作返回结构化内容。写操作返回原操作标识及以下结果：

| `status` | 含义 |
| --- | --- |
| `committed` | 变更已正式确认并在本节点应用 |
| `rejected` | 本次操作被明确拒绝，包含原因 |
| `unknown` | 原操作结果尚未确认，应恢复原回执 |

工具桥为一次状态意图生成稳定 operation ID。相同 ID 和原请求重试返回相同结果；相同 ID 携带不同请求会被拒绝。新的调用 ID 表示新意图，即使正文相同也不会自动合并。

单机和分布式执行同一套 schema、身份、权限及前置条件验证。多次工具调用不自动组成跨材料事务。`replace` 的两记录变更，以及执行准入的控制变更各有原子边界，不能据此推断所有科研流程都具有自动事务。

匹配共同触发规则的状态变化与相应触发发生项在一次提交中确认；状态拒绝不会留下可执行的触发。这个内部边界保证发生项不因进程重启丢失，不代替跨材料科研审核或结果汇总。

worker 已退出时，框架继续追踪它已登记的原操作；工具 handler 尚未退出时不会伪造退出。生命周期、状态回执和用量结算的关系见 [runtime.md](runtime.md)。

## 6. 文件和导出

文件以受控内容引用保存，模型不能传任意本地路径让状态工具读取。可信上传层导入内容，记录以摘要、大小和类型关联；共享文件准备并校验后再参与正式状态提交及同步。

`export` 生成仅含获准记录和字段的 JSON 内容引用。下载时按当前权限逐条计算导出摘要。材料或可见字段发生变化时，旧链接返回 `export_expired`，用户可重新导出。摘要一致时复用已有文件，文件缺失或损坏时重建同一份导出。实例私有内容仍按实例保存。

异步状态工具和网页下载在独立的只读 SQLite 快照中逐条生成或校验导出，不长时间占用主连接的写事务。记录、引用目标与授权判断使用同一读取快照；并发写入不会混入半新半旧的结果。每个节点最多同时处理两个导出或导出校验，其余异步等待。生成后用短事务再次检查当前权限与配置，再登记结果；期间权限撤销或配置变化时不发布文件。取消请求会通知读取工作停止。正在计算文件摘要的请求在当前读取块结束后退出。等待同一文件校验的请求可以独立取消。节点等待读取连接和文件释放后删除临时文件并归还导出名额。登记或提交失败时，清理本次新增文件，保留此前已有的相同内容。同步 Python `read_export` 仍是阻塞接口；异步调用可使用 `resolve_export_async`。

## 7. 删除的接口

`own_submission`、`proposal_collection`、`review_policy`、`finalization` 及专用提案/反馈用途不属于现行契约。写参数中的 `source_proposal`、`result_refs`、`feedback_refs` 不再接受。

旧调用返回未知工具或参数错误，旧配置被加载器拒绝。没有别名、自动转换或旧提案处理模式。原生提案使用 state.propose 和材料 proposal 配置；普通业务请求仍可用列表表达。出处档案中的旧工具文字属于原材料，不构成运行接口。


## 引用前置条件与历史引用

状态字段的可选 `reference_where` 在 append/replace 内实际评估，分别约束 scalar record_ref 或数组中的每个引用。检查在确认头上进行，不是在模型开始时只检查一次。目标存在但条件不满足或条件字段不可读时返回 invalid_reference；网络提交可以包装为 candidate_rejected，并不会产生新记录。条件不新增工具，不授权额外读写。

数组字段可用 `minItems`、`maxItems` 限制长度。Danus 的结案依据要求至少一个 active/verified 的事实节点。对象正文保留数学符号中的字面点号，例如词条 `1+2+...+n` 在读写时保持同一个键。

字段没有该项时，历史记录、撤销理由、书目勘误和审核报告仍可引用作废记录。条件通过只说明当前直接引用符合配置，不能证明内容正确或传递前提全都有效；后继复查仍属于科研流程。

记录引用的等值查询使用 `where: {domain.corrects: {eq: {material: sources, id: ...}}}`；contains 用于引用数组。不要把 `{material,id}` 在 where 中直接误当作操作符对象。查询未默认返回 void 记录，调查失效资料时显式使用 include_void。

### 离线追加

在共享材料 YAML 顶层设置 `offline_append: true`，允许作者把新记录签名保存于本机。适用于笔记、提案和审核意见。已分配的记录 ID 和操作 ID 在重连后继续使用。收到 `saved_locally` 即可保存该 ID；`committed` 表示记录已进入共享视图和触发规则。本机可按权限用 `get` 或 `query` 读取已保存记录。前者返回 `sync_status: saved_locally`，后者用 `locally_saved_indices` 标明此页尚待同步的行。操作员可通过 `GET /api/network/pending` 查看本机待同步正文。事实表和结案状态应使用仲裁确认。

工作台材料状态接口 `/api/workbench/material-status` 每页最多返回 40 条。首屏统计当前可见记录，续页分别从已确认记录和本机草稿的上次位置读取，再按创建时间与记录编号合并。相同时间和缺少时间的记录也按编号连续翻页。工作台首次遇到可见草稿时建立本机分页索引，并开始跟踪该材料的草稿变化。收到终局回执、出现新草稿或草稿的显示内容改变，继续加载时会重新取第一页及计数。补交诊断、其他材料的写入或已回滚的改动均保留当前页。


`reference_where.status` 可为精确字符串或非空允许列表，例如 `[unreviewed, verified]`，可保留探索阶段的未核验依赖而拒绝 dead。明确指向材料时还可核对其一个标量业务字段，例如 `domain.exit_code: 0`。用 `any_of` 包含多组条件，组内须全部满足，组间任一组满足即可。引用字段不可读仍统一拒绝，写入时在当前确认头检查。这不是传递级联算法，历史正文不改写。


### 留言板写入与版本

`state.describe` 对留言板返回 `board_permissions`，包括开题资格、回帖范围、本人更正及管理资格。有绑定回帖资格时还返回本轮已获准的主题引用。角色通过 `state.append` 创建首帖或回复；写入端会解析 thread_ref 与 reply_to 并在确认顺序中检查主题状态、绑定任务和写入授权。

`state.board` 的 operation 可为 edit、withdraw、rename、close、reopen、archive、hide。edit 的 domain 是需要修改的字段，null 移除可选字段。rename 需要 title，除 edit 外均需 reason。读取当前帖子的 board_version（未记录时为初始版本 1）；提交 expected_version 可以避免覆盖并发处理。已确认的操作以原 ID 更新帖子，回执给出新版本。访问更早版本用 `state.get` 的 board_version 正整数参数；管理员和仍有本人更正权的作者可按现行读权限读取。被管理者隐藏的历史正文仅对有相应管理权的读者开放。管理历史外部引用话题时，状态保存在本板；被引用的任务或资料保持自己的生命周期。

引用数组可用 `uniqueItems: true` 拒绝重复引用，与 minItems、maxItems 共同约束数量。舆情主持批次要求五个不同的已授权研究帖；校验使用写入者能读到的记录字段。

留言板上的引用字段可加 `same_topic: true`，仅允许引用同板同一主题的帖子。引用条件里的 `author.role_id` 可填写角色或角色列表，校验使用获权可见的原始作者。

未迁移的核心模板和自定义方案可使用系统目标状态：每个课题的系统目标状态供总览和执行提示词使用，有自定义阶段的方案由主节点建立唯一的 `project_goal` 记录。已迁移任务模板没有系统 `goal` 或 `project_goal` 记录，任务阶段保存在各自 `tasks` 记录的 `domain.stage`，不通过 `goal` 材料切换。`state.describe` 的 `project_goal` 部分列出记录编号、阶段角色与允许的转换。用 `state.get` 读取当前阶段，获准角色用 `state.set_status` 切换，例如 `{"material":"goal","id":"project_goal","status":"开发","expected_status":"规划"}`。如需防止阶段切走再切回时误用旧界面，可用 `state.get(include_revision=true)` 取得版本，一并发送 `expected_revision`。重复追加、替换、作废及从 `complete` 返回均会被拒绝。

配置了 `project.completion.goal` 的未迁移方案以原验收材料的成功写入作为结项签收。同一次提交还会更新项目目标，其状态说明保留验收引用、授权作者及操作编号。直接切换目标到 complete 时，须提交符合原结项规则的已确认记录；配置了单独结案回执时须同时引用回执和其实际目标。已迁移任务模板不设置 `project.completion.goal`，而由 `project.completion` 的 `where` 条件判定正式材料记录。
