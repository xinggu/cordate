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

## 步骤与角色

| 上游步骤 | 本项目中的执行 |
| --- | --- |
| 接收题目与尝试上限 | 主节点的 coordinator 固定输入，派出第一条 generate 任务。 |
| Generator | 读取绑定题面，提交自包含的自然语言证明、反例或明确的缺口。 |
| Verifier | 候选提交触发新 verifier，只投影当次题面和证明。它保存核查报告，再给该候选定为 correct、minor_fixes 或 critically_flawed。 |
| Reviser | 协调者依据 minor_fixes 创建修订任务，附上前稿和反馈。修订者写新候选，自动触发独立复核。 |
| 重新生成 | critically_flawed 且预算尚余时，协调者发布新的 generate 任务。前版与报告引用留在任务中供追溯，生成者看不到前稿或评语。 |
| 终止 | 正确即归档。没有通过时，达到上限即归档未解决的缺口。协调者用成果引用结束本题。 |

协调者是本框架增设的模型角色。角色和记录权限、触发绑定、终态所需证据、通过状态及项目完成信号由框架检查。协调者负责对齐任务、原题、候选与核查报告，核对证据仍有效，再按上限和判决发下一项任务。候选数上限由协调者按记录执行，属于科研协议。模型负责语义对应、避免重复与数学正确性。固定的同实例 flow 无法单独表达这三种依审查结果选择的角色交接，配置使用原生 triggers。实例对话和执行用量沿用原有执行端。

## 科研材料

| 上游概念 | 原生材料及写入者 |
| --- | --- |
| 问题与预算 | `problems` 由协调者固定原题和上限，结束研究时必须附理由与证据。 |
| 生成或修订的输入 | `work` 保存题目、序号和必要引用。受派角色只能处理绑定任务，done 需要产物引用。 |
| 候选解答 | `candidates` 保存每版完整的题面与证明，关联原任务。只有验证者可改变其审核状态。 |
| 独立意见 | `reviews` 保存验证者绑定的候选、判断及具体理由。 |
| 最终答复 | `solutions` 直接引用 active 且 correct 的候选及核查报告，原证明可原样读取。`unresolved` 引用末次候选和报告，另写未解决的缺口。两类结果均由协调者发布。 |

定义和假设在题面与各版证明中给出。依赖外部文献的步骤应记录所据版本、定位、定理假设及证据范围。书目信息勘误可在核查报告中说明，保留原候选 ID。实质前提受影响时，协调者应根据任务引用回查受影响的版本、重新验证。状态层检查写入时的直接引用，科学影响范围由角色复查。

## 文献工具

- `searxng_search` 复用 STORM 的搜索实现。节点设置 `SEARXNG_URL`，可选 `SEARXNG_API_KEY`。发送搜索词并返回实际命中的标题、URL 和摘要片段，搜索为空和服务故障分别返回。
- `read_arxiv` 按带版本的 arXiv 标识和字符偏移，只读访问 arxiv.org 的 HTML 论文。返回当前正文片段、稳定版本 URL 和下页偏移。部分论文仅有 PDF，使用执行端实际提供的通用下载/阅读能力，不为此新增方案工具。

两个工具都只做外部 HTTP 读取，依赖 httpx，不写研究材料。角色自行将实际用到的证据写进证明或报告。搜索片段和有限算例只支持其实际覆盖的结论。上游使用 Gemini Deep Think、Google Search 和浏览能力，本例使用节点选择的模型与以上文献工具。模板没有 Google 内部模型编排及推理算力配置。

本案例用真实 Node、状态工具和受控角色输出验证交接与权限，运行 `python -m unittest discover -s tests -p test_aletheia_profile.py` 可复核。验证范围包括修订、重做、通过、耗尽、没有证据时拒绝结案，以及 worker 失败后的续轮。

本模板采用目标阶段调度。协调岗位须先切到对应阶段再派发任务，在最终验收阶段保存本模板原有的结项记录；成功提交时，工作台同时确认 complete 并记录验收引用。各岗位与允许的退回路径见本目录的 states/goal.yaml、角色权限及[内置模板阶段表](../../docs/reference-profiles.md#内置模板的阶段退回与最终验收)。
