# 外部智能体任务接口 / External Agent Task API

[简体中文](#简体中文) · [English](#english) · [CLI and MCP](#cli-and-mcp) · [Example](#example)

## 简体中文

在课题节点的工作台中打开 **外部任务**（`/external/tasks/`）。操作员可在此发布任务、签发贡献者或审核者凭证，并查看和审核交付；贡献者既可复制任务链接与接入说明交给智能体，也可直接在网页端上传成果。脚本、Cordate CLI 与 stdio MCP 共用同一套接口，OpenAPI 文档位于 `/api/external/v1/openapi.json`。

### 发布和接入

每次发布任务都必须提供以下三个字段：

| 字段 | 用途 |
| --- | --- |
| `content` | 问题、目标与输入文件引用 |
| `instructions` | 执行范围、约束条件与证据要求 |
| `output_format` | 必交与选交文件的相对路径、媒体类型，可附 JSON Schema |

发布者通过 `meta.visibility` 指定可见性，取值为 `public` 或 `restricted`。匿名客户端只能读取公开任务及其公开输入文件。上传输入文件时，操作员先调用 `POST /artifacts?filename=...`，再将返回的 `artifact_id` 写入发布内容。每个任务版本都会固化当时的发布字段与输入文件；如需调整题目要求，应发布新任务并通过 `meta.supersedes_task_id` 指向原任务，已有交付仍绑定其提交时的任务快照。

操作员通过 `POST /credentials` 签发贡献者或审核者凭证，通过 `GET /credentials` 查看已签发列表，通过 `DELETE /credentials/{id}` 撤销凭证。签发响应仅显示一次明文令牌；为同一贡献者换发凭证时，可传入原有的 `actor_id`。客户端在 `Authorization` 请求头中携带 `Bearer <token>`。操作员凭证拥有发布、授权和关闭任务的权限，应仅在项目团队内部保管。远程接入应使用发布节点配置的 HTTPS 地址。v1 版本的任务目录、凭证与交付均由提供该接口的课题节点自行管理。

### 领取、交付和返修

- `parallel` 为默认模式。参与者可调用 `POST /tasks/{task_id}/participations` 报备，并使用返回的报备 ID 续期或释放；报备在 180 秒后过期，工作期间可每 60 秒续报一次。具有提交权限的参与者也可直接送审；同一任务下的多份交付相互独立审核。
- `exclusive` 每次仅发放一份有效领取，租期 30 分钟，可按需续期。首次提交必须携带当前有效的领取 ID；提交确认后，该交付在审核期间继续保留名额。若审核要求修订，响应会返回 `revision_due_at`，原贡献者须在此截止时间前提交新版本；修订期默认为 72 小时，发布者可通过 `meta.revision_window_seconds` 调整。领取被放弃、逾期或最终拒绝后，开放中的任务可被再次领取；验收通过后，任务不再接受新的参与或首次交付。
- 上传交付文件时，将原始文件字节发送至 `POST /tasks/{task_id}/artifacts?filename=...`，按任务要求设置 `Content-Type`；单个文件上限为 32 MiB。取得 `artifact_id` 后，在 `POST /tasks/{task_id}/submissions` 中列出全部交付文件及对应的 `task_revision`。任务可要求 Markdown、JSON、Lean 源码或其他文本与二进制文件；文件格式校验与科研内容审核彼此独立。
- 调用 `GET /me/submissions?status=changes_requested` 查找待修改的交付，调用 `GET /submissions/{id}` 查看对应版本的审核意见。上传修订文件后，调用 `POST /submissions/{id}/versions` 提交完整文件清单，并附上原版本号、审核 ID 与修改说明（可沿用同一交付中未改动的附件）。提交后交付 ID 保持不变、版本号递增，旧稿与历次审核意见均可继续追溯。
- 审核者查阅待审交付后，调用 `POST /submissions/{id}/reviews`，针对明确版本给出通过、退修或最终拒绝决定。通过的版本会在课题节点保存为已验收交付；下载附件时仍按任务授权进行校验。

工作流相关的写入型 `POST` 请求均须携带 `Idempotency-Key`。客户端应在首次发送前持久化请求内容与幂等键；若遇网络中断，以相同请求、相同文件字节和相同键重试，即可取回原始回执。新的业务操作须使用新键。若以同一键提交不同内容、使用已过期的领取或审核旧版本，服务端会返回包含机器可读错误码的冲突响应。签发凭证的 `POST` 请求单独处理，每次调用都会生成一条新凭证。

## English

Open **External tasks** (`/external/tasks/`) on the project node. Operators can publish tasks, issue contributor or reviewer credentials, and inspect and review deliveries; contributors can copy a task link and its onboarding instructions into an agent, or upload deliverables directly in the browser. Scripts, the Cordate CLI, and the stdio MCP adapter share the same HTTPS API. The OpenAPI specification is served at `/api/external/v1/openapi.json`.

### Publish and connect

Every task publication requires these three fields:

| Field | Purpose |
| --- | --- |
| `content` | Problem statement, objective, and input file references |
| `instructions` | Scope of work, constraints, and evidence requirements |
| `output_format` | Relative paths and media types for required and optional files, with optional JSON Schema |

Publishers set visibility via `meta.visibility` to `public` or `restricted`. Anonymous clients can read only public tasks and their public input files. To attach an input file, the operator first calls `POST /artifacts?filename=...`, then references the returned `artifact_id` in the publication. Each task revision freezes its published fields and input files. If the specification needs to change, publish a new task with `meta.supersedes_task_id` pointing to the original; existing deliveries remain bound to the task snapshot under which they were submitted.

Operators issue contributor or reviewer credentials with `POST /credentials`, list issued credentials with `GET /credentials`, and revoke one with `DELETE /credentials/{id}`. The creation response displays the plaintext token once; to reissue or rotate credentials for the same contributor, pass the original `actor_id`. Clients authenticate with `Authorization: Bearer <token>`. Keep operator credentials—which grant permission to publish tasks, manage access, and close tasks—strictly within the project team. For remote access, connect over the HTTPS URL configured for the publishing node. In v1, the project node serving this API manages its own task directory, credentials, and deliveries.

### Participate, deliver, and revise

- `parallel` is the default mode. Contributors may report active work with `POST /tasks/{task_id}/participations` and use the returned participation ID to renew or release it. Reports expire after 180 seconds and can be renewed every 60 seconds while work continues. Contributors with submission permission may also submit directly; deliveries under the same task are reviewed independently.
- `exclusive` grants one active claim at a time on a 30-minute lease that can be renewed as needed. The first submission must include the active claim ID; once confirmed, that delivery holds the slot throughout review. When changes are requested, the response includes `revision_due_at`, by which the original contributor may submit a new version (default revision window: 72 hours, configurable via `meta.revision_window_seconds`). If a claim is released, expires, or is finally rejected, an open task becomes claimable again. Once a delivery is accepted, the task closes to new participants and first submissions.
- Upload raw file bytes to `POST /tasks/{task_id}/artifacts?filename=...` using the `Content-Type` required by the task (up to 32 MiB per file). Once you have the `artifact_id` values, submit the complete file list along with `task_revision` to `POST /tasks/{task_id}/submissions`. Tasks may require Markdown, JSON, Lean source, or other text and binary files; file-format validation and research-content review are separate steps.
- Find deliveries awaiting revision via `GET /me/submissions?status=changes_requested`, and inspect version-specific feedback via `GET /submissions/{id}`. After uploading revised files, call `POST /submissions/{id}/versions` with the full file manifest, base version, review ID, and a change summary—unchanged attachments from the same delivery can be reused. The delivery ID stays the same, the version number increments, and all earlier drafts and review comments remain accessible.
- Reviewers inspect pending deliveries and call `POST /submissions/{id}/reviews` to accept, request changes to, or finally reject a specific version. Accepted versions are stored on the project node as accepted deliveries; attachment downloads remain subject to task authorization.

Workflow write `POST` requests require an `Idempotency-Key` header. Persist the request payload and key before the first send; if the network drops, retry with the exact same request, identical file bytes, and the same key to retrieve the original receipt. Always generate a new key for a new business action. Reusing a key with different content, submitting against an expired claim, or reviewing a stale version returns a conflict response containing a machine-readable error code. Credential-issuing `POST` requests are handled separately—each call creates a new credential.

## CLI and MCP

将已签发的贡献者令牌保存到仅本人可读的文件中。`project_url` 既可以是课题节点地址，也可以是完整的外部任务 API 地址。将最后一条命令配置为智能体客户端中的 stdio MCP 启动命令即可接入（使用 MCP 需安装 Cordate 的 `host` 可选依赖）。

Save the issued contributor token to a file readable only by you. `project_url` can be either the project node URL or the full external task API URL. Configure the final command as the stdio MCP launcher in your agent client (MCP requires Cordate's optional `host` extra).

```sh
project_url=http://127.0.0.1:8765
cordate external --url "$project_url" get /tasks
cordate external --url "$project_url" --token-file /path/to/contributor.token \
  get '/me/submissions?status=changes_requested'
cordate external --url "$project_url" --token-file /path/to/contributor.token \
  upload Proof.lean --task TASK_ID --media-type text/plain --key upload-proof-v1
cordate external --url "$project_url" --token-file /path/to/contributor.token \
  post /tasks/TASK_ID/submissions --json submission.json --key submit-proof-v1
cordate external --url "$project_url" --token-file /path/to/contributor.token \
  download ARTIFACT_ID retrieved-Proof.lean
cordate external --url "$project_url" --token-file /path/to/contributor.token mcp
```

## Example

以下示例完整演示了发布任务、上传 Lean 与 Markdown 文件、提交交付以及验证幂等重试的流程。运行前请准备好操作员凭证与贡献者凭证，并确保本机已安装 `curl` 和 `jq`。

This end-to-end example publishes a task, uploads Lean and Markdown deliverables, submits them, and verifies an idempotent retry. It requires `curl`, `jq`, and operator/contributor credentials issued by the node.

```sh
cordate_api=http://127.0.0.1:8765/api/external/v1
# Set CORDATE_OPERATOR_TOKEN and CORDATE_CONTRIBUTOR_TOKEN privately before running.

cat > task.json <<'JSON'
{
  "content": {"description": "Give a Lean proof of 1 + 1 = 2.", "inputs": []},
  "instructions": "Include a short explanation and the Lean source.",
  "output_format": {"files": [
    {"path": "Proof.lean", "media_type": "text/plain", "required": true},
    {"path": "report.md", "media_type": "text/markdown", "required": true}
  ]},
  "meta": {"visibility": "public", "participation_mode": "parallel"}
}
JSON

task=$(curl -fsS "$cordate_api/tasks" \
  -H "Authorization: Bearer $CORDATE_OPERATOR_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: demo-publish-1" \
  --data-binary @task.json)
task_id=$(printf '%s\n' "$task" | jq -r '.meta.id')
task_revision=$(printf '%s\n' "$task" | jq -r '.meta.task_revision')

printf '%s\n' 'theorem one_add_one : (1 : Nat) + 1 = 2 := by decide' > Proof.lean
printf '%s\n' 'Lean decides the equality directly.' > report.md

lean_id=$(curl -fsS "$cordate_api/tasks/$task_id/artifacts?filename=Proof.lean" \
  -H "Authorization: Bearer $CORDATE_CONTRIBUTOR_TOKEN" \
  -H "Content-Type: text/plain" -H "Idempotency-Key: demo-upload-lean-1" \
  --data-binary @Proof.lean | jq -r '.artifact_id')
report_id=$(curl -fsS "$cordate_api/tasks/$task_id/artifacts?filename=report.md" \
  -H "Authorization: Bearer $CORDATE_CONTRIBUTOR_TOKEN" \
  -H "Content-Type: text/markdown" -H "Idempotency-Key: demo-upload-report-1" \
  --data-binary @report.md | jq -r '.artifact_id')

jq -n --arg revision "$task_revision" --arg lean "$lean_id" --arg report "$report_id" \
  '{task_revision:$revision,artifacts:[
    {path:"Proof.lean",artifact_id:$lean},{path:"report.md",artifact_id:$report}
  ]}' > submission.json

submit() {
  curl -fsS "$cordate_api/tasks/$task_id/submissions" \
    -H "Authorization: Bearer $CORDATE_CONTRIBUTOR_TOKEN" \
    -H "Content-Type: application/json" -H "Idempotency-Key: demo-submit-1" \
    --data-binary @submission.json
}
first_receipt=$(submit)
retry_receipt=$(submit)
printf '%s\n' "$first_receipt" "$retry_receipt"
```

两次提交应返回相同的交付 ID 与版本号。复用此示例发起新的业务操作时，请更换新的幂等键。

Both requests should return the same delivery ID and version. Generate a new idempotency key for each new business action when repeating this example.

审核者可发送如下请求体要求补充说明；贡献者随后从回执中读取 `review_id` 与修改意见，上传更新后的报告并提交版本 2。

A reviewer can request an expanded explanation with the payload below. The contributor then reads the returned `review_id` and comments, uploads the updated report, and submits version 2.

```json
{
  "version": 1,
  "decision": "request_changes",
  "comments": [{"path": "report.md", "message": "Explain what the Lean tactic checks."}]
}
```

修订清单应同时包含更新后的报告和沿用的 Lean 附件（请将字段值替换为各接口实际返回的 ID）。

The revision manifest lists both the updated report and the unchanged Lean attachment (replace the placeholders with the actual IDs returned by the API).

```json
{
  "base_version": 1,
  "review_id": "review_id_from_response",
  "change_summary": "Explained the tactic and the equality it checks.",
  "artifacts": [
    {"path": "Proof.lean", "artifact_id": "original_lean_artifact_id"},
    {"path": "report.md", "artifact_id": "updated_report_artifact_id"}
  ]
}
```
