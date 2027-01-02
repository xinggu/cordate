# Aletheia 数学研究案例

输入一道数学题，生成者给出完整候选证明，验证者在独立新会话中检查。可局部修复的错误交给修订者，根本性缺陷触发重新求解。任一新版本都要重新验证。运行结束后可以看到获验证者通过的证明，或看到耗尽尝试时仍未解决的具体问题。[Google DeepMind 方法图](https://deepmind.google/blog/accelerating-mathematical-and-scientific-discovery-with-gemini-deep-think/) · [论文 §2](https://arxiv.org/html/2602.10177v3#S2)

## 创建课题

在框架根目录运行，模型标识填写为本节点实际可用的模型。

```bash
.venv/bin/python -m cordate init workspace/aletheia --template aletheia --model YOUR_MODEL_ID
.venv/bin/python -m cordate validate workspace/aletheia
.venv/bin/python -m cordate run workspace/aletheia --no-auto-drive
```

在工作台配置页编辑根目录 `project.yaml` 的 `problem` 换题，编辑 `assets/limits.json` 的 `max_attempts` 设置候选版本上限。磁盘题面路径是 `workspace/aletheia/project.yaml`，上限在 `workspace/aletheia/agent-profiles/aletheia/assets/limits.json`。结束预览并执行 `run workspace/aletheia` 可启动研究。默认题是 ACGKMP 的二进区间计数问题。协调者首次运行会固定题面和上限，后续轮次沿用同一条记录。每个项目运行一道题。

模型、执行端和可选思考程度沿用框架部署设置。每个科学角色都使用新会话。默认允许三个候选版本，包含初稿、修订稿和重做稿。这个数由本案例选择，论文只说明预设尝试上限。失败 worker 的重试、协调轮次和工具调用单独计数。可按运行成本另外设置框架支持的项目配额。

## 提示词保真范围

上游固定提交包含 22 份带题面和答复的 TeX 文件。我们提取了所有 41 处 `problem` 正文，相同字节只保存一份，共 32 份。清单将每处摘录映射到原始文件、从零起算的半开字节区间、整文件与摘录的 SHA-256。默认工作题面直接复制自公开原文。切换到使用自定义 LaTeX 宏的题目时，把清单中该题的 `preamble_definitions` 一并附在工作题面上。跟进题应补齐题目明确依赖的前提。部分上游记录包含不同模型或消融实验，清单按题面出处登记。[题面与校验清单](assets/provenance.json) · [原始发布与许可](NOTICE.md)

在固定提交和论文中可以查到用户题面、模型答复及三角色分工，未找到 Generator、Verifier、Reviser 的逐字系统提示词。三个角色的运行指令是依据公开方法编写的本地适配。随模板分发的是题面和归属信息，角色只加载自己所需的资产。默认执行不加载其他题、公开解答、其他会话或生成者私有推理。[公开发布仓库](https://github.com/google-deepmind/superhuman/tree/9b620a92886b3a7655b30ddcfe36e725e9596509/aletheia) · [本地角色指令](prompts/)

## 任务模型：6 个材料

本例使用 Cordate 原生任务协作模型，不设 `goal` 阶段、材料触发器或旧 `work` 列表。保留 6 个材料：

`tasks`、`problems`、`candidates`、`reviews`、`solutions`、`unresolved`。

三种任务类型由 `agents.yaml` 顶层 `tasks:` 编译生成，均由 coordinator 创建：

| 任务类型 | 承接角色 | 派发 | 输入与结果 |
| --- | --- | --- | --- |
| `generate` | generator | dedicated | `stage=generate`、`statement`、`attempt`、`problem_ref`，重做时可带前版与报告引用；写新 `candidates`，任务结果 `candidate_ref` |
| `revise` | reviser | dedicated | `stage=revise`，额外包含 `previous_text` 与前次核查 `feedback`；写新 `candidates`，任务结果 `candidate_ref` |
| `verify` | verifier | dedicated | `candidate_ref`、`problem_ref`、`statement`、`solution`；写 `reviews`、更新候选判决，任务结果 `review_ref`，任务 outcome 为 `correct`/`minor_fixes`/`critically_flawed` |

协调者用 `task.delegate` 创建任务、用 `task.cancel` 取消仍打开的任务；任务记录不能通过普通 `state.*` 修改，已完成任务不可取消或改写。`generate`/`revise` 的候选写入并获得 committed 回执后，角色用 `task.reply` 提交 `candidate_ref` 与 `evidence_refs`；`verify` 先保存完整报告并更新候选状态，再用 `task.reply` 提交判决与 `review_ref`。

## 步骤与角色

| 上游步骤 | 本项目中的执行 |
| --- | --- |
| 接收题目与尝试上限 | 主节点 coordinator 在 `problems` 固定输入，创建第一条 `generate` 任务。 |
| Generator | 读取绑定任务的题面，提交自包含的自然语言证明、反例或明确缺口；任务完成后候选为待验证。 |
| Verifier | coordinator 为待验证候选创建独立 `verify` 任务；verifier 只读绑定任务中的题面/候选与候选元数据，保存 `reviews`，并将候选定为 `correct`、`minor_fixes` 或 `critically_flawed`。 |
| Reviser | 协调者依据 `minor_fixes` 创建 `revise` 任务，附前稿与反馈；修订者写新候选并重新送审。 |
| 重新生成 | `critically_flawed` 且预算尚余时，协调者发布新的 `generate` 任务。前版与报告引用留在任务输入供追溯，生成者的任务投影不包含前稿或评语正文。 |
| 终止 | 正确即归档。没有通过时，达到上限即归档未解决缺口。协调者用成果引用将 `problems` 置为 `finished`。 |

协调者是本框架增设的模型角色。角色权限、任务绑定、输入投影、结果契约、候选判决状态及项目完成信号由框架检查。协调者负责对齐任务、原题、候选与核查报告，核对证据仍有效，再按上限和判决发下一项任务。候选数上限由协调者按记录执行，属于科研协议。模型负责语义对应、避免重复与数学正确性。

## 科研材料

| 上游概念 | 原生材料及写入者 |
| --- | --- |
| 问题与预算 | `problems` 由协调者固定原题和上限，结束研究时必须附理由与证据。 |
| 任务与输入 | `tasks` 保存生成、修订与验证任务的输入、绑定、阶段结果和判决 outcome。 |
| 候选解答 | `candidates` 保存每版完整题面与证明，关联原任务 `work_ref`。只有 verifier 可改变审核状态。 |
| 独立意见 | `reviews` 保存 verifier 绑定的候选、判断及具体理由。 |
| 最终答复 | `solutions` 直接引用 active 且 `correct` 的候选及核查报告，原证明可原样读取。`unresolved` 引用末次候选和报告，另写未解决缺口。两类结果均由协调者发布。 |

定义和假设在题面与各版证明中给出。依赖外部文献的步骤应记录所据版本、定位、定理假设及证据范围。书目信息勘误可在核查报告中说明，保留原候选 ID。实质前提受影响时，协调者应根据任务引用回查受影响版本、重新验证。状态层检查写入时的直接引用，科学影响范围由角色复查。

verifier 的 `candidates` 读权限只投影标识与状态，不读取其他候选正文；候选题面和证明来自绑定 `verify` 任务快照。候选状态写入仍由 verifier 使用原生 `state.set_status` 完成，状态要求 reason 与报告证据。

## 文献工具

- `searxng_search` 复用 STORM 的搜索实现。节点设置 `SEARXNG_URL`，可选 `SEARXNG_API_KEY`。发送搜索词并返回实际命中的标题、URL 和摘要片段，搜索为空和服务故障分别返回。
- `read_arxiv` 按带版本的 arXiv 标识和字符偏移，只读访问 arxiv.org 的 HTML 论文。返回当前正文片段、稳定版本 URL 和下页偏移。部分论文仅有 PDF，使用执行端实际提供的通用下载/阅读能力，不为此新增方案工具。

两个工具都只做外部 HTTP 读取，依赖 httpx，不写研究材料。角色自行将实际用到的证据写进证明或报告。搜索片段和有限算例只支持其实际覆盖的结论。上游使用 Gemini Deep Think、Google Search 和浏览能力，本例使用节点选择的模型与以上文献工具。模板没有 Google 内部模型编排及推理算力配置。

本案例用真实 Node、状态、任务工具和受控角色输出验证交接与权限，运行 `python -m unittest discover -s tests -p test_aletheia_profile.py` 可复核。验证范围包括修订、重做、通过、耗尽、没有证据时拒绝结案，以及 worker 失败后的续轮。

本模板不使用 `goal` 阶段或材料触发器；项目完成由 `problems` 的 `finished` 状态与保存的 `solutions`/`unresolved` 成果引用确认。
