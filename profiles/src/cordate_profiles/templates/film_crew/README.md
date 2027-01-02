# 短片制作

参考 [ViMax](https://github.com/HKUDS/ViMax/tree/fd4b72e7731be6e5f88486206d25ea59849b0285)。源文件、原始许可和 SHA-256 在 assets/upstream 中。运行入口是 agents.yaml。

| 上游材料 | 工作台材料 |
|---|---|
| 任务和依赖 | `tasks` 任务系统（`task.delegate` / `task.reply`）与任务输入中的 `inputs` 引用 |
| 讨论与质询 | discussion 的主题与回帖 |
| 剧本、镜头、文字规划与剪辑版本 | assets_log / plans / cuts，关联具体文件和证据 |
| 版本化文件 | shared_files，与本机共享文件夹同步 |

| 阶段 | 承接角色 |
|---|---|
| 总体计划、返工、验收 | 导演 |
| writer | 编剧 |
| artist | 分镜与画面 |
| editor | 剪辑与交付 |

从创意、已有剧本或故事文本提取片长、画幅、风格和交付要求。锁定剧本与人物设定后派镜头任务，可并行制作不同场景；所有镜头用场次和镜号命名。用户只需要文字规划时，编剧在 plans 保存完成的分场、分镜和输入版本。制作成片时，剪辑读取镜头顺序和版本，输出 MP4。复核镜头顺序、时长、人物连续性及音轨；缺镜头时只返工受影响段落。

draw_frame 以画面分层参数制作真实 PNG，render_movie 将指定镜头与可选音轨合成为 MP4。两者将产物保存到共享材料。节点安装 cordate-profiles[film]，亦可使用系统 FFmpeg。可直接使用拍摄素材或外部生成镜头；静帧预演是否满足交付要求由题面决定。

模板共使用 8 个材料：`tasks`、`assets_log`、`cuts`、`delivery`、`discussion`、`plans`、`shared_files`、`user_messages`。导演用 `task.delegate` 创建 `writer`、`artist`、`editor` 任务（dedicated，受各组 `max_concurrent` 限制），输入在 `domain.input`（`goal`、`inputs`、可选 `topic`）。岗位把剧本、画面、成片等真实成果写入领域材料，再用 `task.reply` 提交摘要、理由与真实 `evidence_refs`；`done` 必须附成果证据，`blocked` 必须说明理由。任务输入 `topic` 会绑定为该执行唯一可回帖主题。导演核对真实文件后写入 `delivery`，其 accepted 记录触发项目完成。

动态镜头可使用 request_shot 和 collect_shot。前者向 OpenRouter 提交文字与可选首帧、尾帧，后者沿原回执查询和下载 MP4。仅在制作节点配置 CORDATE_VIDEO_API_KEY 和 CORDATE_VIDEO_MODEL 时可提交，模型须支持所选时长。该服务按供应商规则计费。没有外部视频服务时仍可用实拍素材或本机分镜完成剪辑。

协调者可发起、关闭和重开讨论。任务输入 `domain.input.topic` 指定该执行可回帖的主题；其他岗位按绑定任务回帖并可更正自己的帖子。所有获准岗位可按板内读权查看正式讨论。

ViMax 的创意、既有剧本与小说有各自的入口。小说路线保留分块、事件、全局人物和带出处的分场检索；已有剧本保留原台词和设定。艺术岗位可用 generate_frame 基于角色、父机位或场景参考图生成候选，再用 select_frame 比较实际像素。制作节点设置 CORDATE_IMAGE_API_KEY、CORDATE_IMAGE_MODEL、CORDATE_VISION_MODEL。依赖供应商能力的请求可能计费。剪辑按所选画幅保留原片段音轨，显式提供全片音轨时替换；静帧预演和文字规划分别按实际产物标明。

本模板使用任务协作模型，没有 `goal` 阶段材料或材料触发器；任务类型与结果契约定义在 `agents.yaml` 的 `tasks:`。导演按真实剧本、镜头与剪辑产物派发后续任务或返工任务；文字规划可以 `plans` 直接验收，成片必须以 `cuts` 验收。`delivery` accepted 后项目完成由运行器确认，不再切换 goal 阶段。
