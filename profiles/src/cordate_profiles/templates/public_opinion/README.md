# 舆情分析

参考 [BettaFish 微舆](https://github.com/666ghj/BettaFish/tree/b67928ff1ce515dd7672408221fb1e9500d0972d)。源文件、原始许可和 SHA-256 在 assets/upstream 中。运行入口是 agents.yaml。

| 上游材料 | 工作台材料 |
|---|---|
| 任务和依赖 | `tasks` 任务系统（`task.delegate` / `task.reply`）与任务输入中的 `inputs` 引用 |
| 讨论与质询 | discussion 的主题与回帖 |
| 信息来源、分渠道调查、最终报告 | sources / engine_reports / reports，保留出处、输入版本和采用的具体帖子 |
| 版本化文件 | shared_files，与本机共享文件夹同步 |

| 阶段 | 承接角色 |
|---|---|
| 总体计划、返工、验收 | 论坛主持人 |
| news | 新闻调查 |
| media | 媒体调查 |
| insight | 历史与数据分析 |
| reporter | 报告编辑 |

界定事件、时间窗口、地区与关注问题。按同一主题并行派发新闻、媒体和历史数据任务，三路各自登记来源后回帖。总结具体分歧和缺证据之处，针对性再派调查。材料齐备后委托报告编辑，检查出处、样本局限与冲突观点，并归档带来源的报告。

searxng_search 查询节点的 SEARXNG_URL 服务，接收搜索词、返回带 URL 的实际搜索摘要；允许直接使用用户提供并可核验的档案。登记来源时保留采集时间与版本，区分检索失败与空结果。

模板共使用 8 个材料：`tasks`、`delivery`、`discussion`、`engine_reports`、`reports`、`shared_files`、`sources`、`user_messages`。主持人用 `task.delegate` 创建 `news`、`media`、`insight`、`reporter` 任务（dedicated），输入在 `domain.input`（`goal`、`inputs`、可选 `topic`）；三路调查任务必须绑定同一主题首帖。岗位把来源与报告写入领域材料，再用 `task.reply` 提交摘要、理由与真实 `evidence_refs`；`done` 必须附成果证据，`blocked` 必须说明理由。任务输入 `topic` 绑定该执行唯一可回帖主题，跨主题回帖被拒绝。主持人核对真实 `reports` 后写入 `delivery`，其 accepted 记录触发项目完成。

协调者可发起、关闭和重开讨论。任务输入 `domain.input.topic` 指定该执行可回帖的主题；其他岗位按绑定任务回帖并可更正自己的帖子。所有获准岗位可按板内读权查看正式讨论。

一项调查使用同一主题。三路调查按段落发初稿和每次反思后的修订，修订回复上一版。主持人按发表顺序从本题收取五条新研究发言，将五个不同的帖子写入 research_posts；系统校验数量、类型、同主题、原作者岗位和板内写权。主持人核实批次边界及发言内容。未满五条时可以先完成阶段性收尾。下轮调查可读取主持意见，编辑从 reports.forum_posts 回溯所采用的发言和直接来源。

| 工具 | 输入与实际操作 |
| --- | --- |
| news_search / media_search | 新闻岗位可选用 TAVILY_API_KEY 做普通、深入、日期、近日或图片检索；媒体岗位可选用 BOCHA_API_KEY 查询博查网页、图片或结构化卡片。联网会将查询词发送给对应供应商。 |
| search_corpus | 历史岗位在节点内检索已共享的 QueryResult JSONL 导出，按关键词、时间、平台、评论或热度返回文件版本、行号与匹配总数。每行至少含 title_or_content，按需提供 platform、publish_time、content_type、engagement。 |
| classify_sentiment | 使用节点预备的五级情绪模型目录 CORDATE_SENTIMENT_MODEL，需要 cordate-profiles[sentiment]，返回逐条分类、置信度和概率。输入在本机处理，部署时核对模型版本与授权。[原模型说明](https://huggingface.co/tabularisai/multilingual-sentiment-analysis) |
| export_report | 编辑从六份上游模板中按题面选择，保存章节、引用、版式和篇幅计划；从核准的 Markdown 排版 HTML 或 PDF，支持引文、表格和已共享的相对路径图片。安装 cordate-profiles[report]，PDF 还需要 Chrome 或 Chromium。 |

数据采集和已有数据库的导出由数据提供方负责。博查、Tavily 和 SearXNG 均为可选来源。检索错误、成功的空结果和未配置应分别记入材料。原项目的网页仪表板及交互图表由工作台的原生材料页和共享附件承接。

本模板使用任务协作模型，没有 `goal` 阶段材料或材料触发器；任务类型与结果契约定义在 `agents.yaml` 的 `tasks:`。主持人根据三路真实来源与主持归纳派发后续调查或报告编辑任务；`reports` 齐备后以引用真实报告的 `delivery` accepted 记录结项，项目完成由运行器确认，不再切换 goal 阶段。
