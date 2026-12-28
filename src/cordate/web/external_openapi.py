"""Machine-readable contract for the public external-task API."""

from __future__ import annotations

EXTERNAL_API_PREFIX = "/api/external/v1"


def _ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def _object(properties, required=()):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


def _array(items):
    return {"type": "array", "items": items}


def _enum(*values):
    return {"type": "string", "enum": list(values)}


def _parameter(name, location, schema, *, required=False, description=None):
    parameter = {"name": name, "in": location, "schema": schema}
    if required:
        parameter["required"] = True
    if description:
        parameter["description"] = description
    return parameter


def _request(schema, media_type="application/json"):
    return {"required": True, "content": {media_type: {"schema": schema}}}


def _response(description, schema=None, media_type="application/json"):
    response = {"description": description}
    if schema:
        response["content"] = {media_type: {"schema": schema}}
    return response


def _operation(name, summary, chinese, schema, *, status="200", public=False,
               path_parameters=(), query_parameters=(), body=None, write=False, binary=False,
               operator_only=False, operator_allowed=False, conflicts=()):
    responses = {
        status: _response("Successful response.", schema, "*/*" if binary else "application/json"),
        "default": _response("Request error.", _ref("Error")),
    }
    if not public:
        responses["401"] = _response("A valid credential is required.", _ref("Error"))
        responses["403"] = _response("The credential does not grant this operation.", _ref("Error"))
    if path_parameters and status != "204":
        responses["404"] = _response("The resource is absent or unavailable to this identity.", _ref("Error"))
    if query_parameters or body is not None or write:
        responses["422"] = _response("Invalid parameters, missing idempotency key, or invalid content.", _ref("Error"))
    if body is not None:
        responses["413"] = _response("The request exceeds the upload or JSON body limit.", _ref("Error"))
    if write:
        responses["409"] = {
            **_response("The state or request key conflicts with an earlier operation.", _ref("Error")),
            "x-error-codes": ["idempotency_conflict", *conflicts],
        }
    security = []
    if public:
        security.append({})
    if not operator_only:
        security.append({"Bearer": []})
    if operator_only or operator_allowed:
        security.append({"OperatorBearer": []})
    operation = {
        "operationId": name,
        "summary": summary,
        "x-summary-zh-CN": chinese,
        "security": security,
        "responses": responses,
    }
    parameters = [
        _parameter(item, "path", {"type": "string"}, required=True)
        for item in path_parameters
    ]
    parameters.extend(query_parameters)
    if write:
        parameters.append(_parameter(
            "Idempotency-Key", "header", {"type": "string", "minLength": 1, "maxLength": 128}, required=True,
            description="Reuse the key with the same request when retrying a write.",
        ))
    if parameters:
        operation["parameters"] = parameters
    if body is not None:
        operation["requestBody"] = body
    return operation


def external_openapi() -> dict:
    """Describe the same versioned API used by external clients."""
    string = {"type": "string"}
    positive_integer = {"type": "integer", "minimum": 1}
    count = {"type": "integer", "minimum": 0}
    date_time = {"type": "string", "format": "date-time"}
    binary = {"type": "string", "format": "binary"}
    inputs = _array(_object({"name": string, "artifact_id": string}, ("name", "artifact_id")))
    task_fields = {
        "content": _object({"description": string, "inputs": inputs}, ("description",)),
        "instructions": string,
        "output_format": _object({
            "files": {**_array(_object({
                "path": string,
                "media_type": string,
                "required": {"type": "boolean"},
                "schema": {"type": "object", "description": "Optional JSON Schema Draft 2020-12 for a JSON output."},
            }, ("path", "media_type", "required"))), "minItems": 1, "maxItems": 32},
        }, ("files",)),
    }
    task_status = _enum("open", "closed")
    mode = _enum("parallel", "exclusive")
    submission_status = _enum("in_review", "changes_requested", "accepted", "rejected", "revision_expired")
    publication_meta = {
        "visibility": _enum("public", "restricted"),
        "participation_mode": {**mode, "default": "parallel"},
        "supersedes_task_id": string,
        "revision_window_seconds": {
            **positive_integer, "maximum": 30 * 86400,
            "description": "Defaults to 72 hours for exclusive tasks and is optional for parallel tasks.",
        },
    }
    task_meta = {
        **publication_meta,
        "id": string,
        "project_id": string,
        "task_revision": string,
        "status": task_status,
        "available": {"type": "boolean"},
        "published_at": date_time,
        "active_reports": count,
        "pending_reviews": count,
        "closed_at": date_time,
        "close_reason": string,
        "accepted_submission_id": string,
    }
    task_required = ("content", "instructions", "output_format", "meta")
    submission_files = _array(_ref("ArtifactLink"))
    submission_version = _object({
        "version": positive_integer,
        "artifacts": submission_files,
        "change_summary": string,
        "review_id": string,
        "submitted_at": date_time,
    }, ("version", "artifacts"))
    review_details = {
        "version": positive_integer,
        "decision": _enum("accept", "request_changes", "reject"),
        "comments": _array(_object({
            "path": string, "location": string, "message": string,
        }, ("message",))),
    }
    credential_metadata = {
        "actor_id": string,
        "credential_id": string,
        "name": string,
        "role": _enum("contributor", "reviewer"),
        "created_at": date_time,
    }
    schemas = {
        "Task": _object({
            **task_fields, "meta": _object(task_meta, (
                "id", "project_id", "task_revision", "visibility", "participation_mode", "status",
            )),
        }, task_required),
        "PublishTask": _object({
            **task_fields, "meta": _object(publication_meta, ("visibility",)),
        }, task_required),
        "TaskList": _object({
            "items": _array(_ref("Task")), "next_cursor": {"type": ["string", "null"]},
        }, ("items", "next_cursor")),
        "ParticipationInput": _object({"task_revision": string}, ("task_revision",)),
        "Participation": _object({
            "participation_id": string,
            "task_id": string,
            "task_revision": string,
            "expires_at": date_time,
            "status": _enum("active", "released", "submitted"),
        }, ("participation_id", "expires_at")),
        "ArtifactLink": _object({"path": string, "artifact_id": string}, ("path", "artifact_id")),
        "Artifact": _object({
            "artifact_id": string, "name": string, "media_type": string, "size": count,
        }, ("artifact_id",)),
        "Submit": _object({
            "task_revision": string,
            "participation_id": string,
            "artifacts": submission_files,
        }, ("task_revision", "artifacts")),
        "Submission": _object({
            "submission_id": string,
            "task_id": string,
            "task_revision": string,
            "version": positive_integer,
            "status": submission_status,
            "artifacts": submission_files,
            "versions": _array(submission_version),
            "reviews": _array(_ref("Review")),
            "created_at": date_time,
            "updated_at": date_time,
            "actor_id": string,
            "participation_id": string,
            "latest_review_id": string,
            "revision_due_at": date_time,
        }, ("submission_id", "version", "status")),
        "SubmissionList": _object({
            "items": _array(_ref("Submission")), "next_cursor": {"type": ["string", "null"]},
        }, ("items", "next_cursor")),
        "ReviewInput": _object(review_details, ("version", "decision")),
        "Review": _object({
            **review_details,
            "review_id": string,
            "submission_id": string,
            "reviewed_at": date_time,
            "revision_due_at": date_time,
            "status": submission_status,
        }, ("review_id", "version", "decision", "comments")),
        "Revision": _object({
            "base_version": positive_integer,
            "review_id": string,
            "change_summary": string,
            "artifacts": submission_files,
        }, ("base_version", "review_id", "change_summary", "artifacts")),
        "CloseTask": _object({"reason": string}, ("reason",)),
        "IssueCredential": _object({
            "name": string, "role": credential_metadata["role"], "actor_id": string,
        }, ("name", "role")),
        "Credential": _object(credential_metadata, tuple(credential_metadata)),
        "IssuedCredential": _object({**credential_metadata, "token": string}, (*credential_metadata, "token")),
        "CredentialList": _object({"items": _array(_ref("Credential"))}, ("items",)),
        "Identity": _object({**credential_metadata, "role": _enum("contributor", "reviewer", "operator")},
                            ("actor_id", "role")),
        "Error": _object({
            "error": _object({"code": string, "message": string, "details": {}}, ("code", "message")),
        }, ("error",)),
    }
    task_path = ("task_id",)
    participation_path = ("participation_id",)
    submission_path = ("submission_id",)
    pagination = (
        _parameter("limit", "query", {**positive_integer, "maximum": 100, "default": 50}),
        _parameter("cursor", "query", {**string, "maxLength": 160}),
    )
    submission_filter = (
        _parameter("status", "query", submission_status),
        *pagination,
    )
    upload_filename = _parameter("filename", "query", {**string, "minLength": 1, "maxLength": 240}, required=True)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Cordate External Tasks",
            "version": "1.0.0",
            "description": "Discover research tasks, report or claim work, and submit artifacts for versioned review.",
            "x-description-zh-CN": "发现科研任务、报备或领取工作，并提交成果进行版本化审核。",
        },
        "servers": [{"url": EXTERNAL_API_PREFIX}],
        "components": {
            "securitySchemes": {
                "Bearer": {"type": "http", "scheme": "bearer", "description": "Project credential."},
                "OperatorBearer": {"type": "http", "scheme": "bearer", "description": "Workbench operator credential."},
            },
            "schemas": schemas,
        },
        "paths": {
            "/openapi.json": {"get": _operation(
                "externalOpenApi", "Read the API description", "获取接口定义", {"type": "object"}, public=True,
            )},
            "/identity": {"get": _operation(
                "readIdentity", "Read the authenticated identity", "获取已认证身份",
                _ref("Identity"), operator_allowed=True,
            )},
            "/credentials": {
                "get": _operation(
                    "listCredentials", "List external credentials", "列出外部接入凭证",
                    _ref("CredentialList"), operator_only=True,
                ),
                "post": _operation(
                    "issueCredential", "Issue a contributor or reviewer credential", "签发贡献者或审核者凭证",
                    _ref("IssuedCredential"), status="201", body=_request(_ref("IssueCredential")), operator_only=True,
                ),
            },
            "/credentials/{credential_id}": {"delete": _operation(
                "revokeCredential", "Revoke an external credential", "撤销外部接入凭证", None,
                status="204", path_parameters=("credential_id",), operator_only=True,
            )},
            "/tasks": {
                "get": _operation(
                    "listTasks", "Discover published tasks", "浏览已发布任务", _ref("TaskList"),
                    public=True, operator_allowed=True, query_parameters=(
                        _parameter("project_id", "query", string),
                        _parameter("status", "query", task_status),
                        _parameter("participation_mode", "query", mode),
                        _parameter("visibility", "query", publication_meta["visibility"]),
                        _parameter("available", "query", {"type": "boolean"}),
                        *pagination,
                    ),
                ),
                "post": _operation(
                    "publishTask", "Publish an immutable task package", "发布固定版本的任务包", _ref("Task"),
                    status="201", body=_request(_ref("PublishTask")), write=True, operator_only=True,
                ),
            },
            "/tasks/{task_id}": {"get": _operation(
                "readTask", "Read a task package", "读取任务包", _ref("Task"), public=True, path_parameters=task_path,
                operator_allowed=True,
            )},
            "/tasks/{task_id}/participations": {"post": _operation(
                "startParticipation", "Report or claim task participation", "并行报备或独占领取", _ref("Participation"),
                status="201", path_parameters=task_path, body=_request(_ref("ParticipationInput")), write=True,
                conflicts=("claim_taken", "task_closed", "stale_version"),
            )},
            "/participations/{participation_id}/renew": {"post": _operation(
                "renewParticipation", "Renew a report or claim", "续期报备或领取", _ref("Participation"),
                path_parameters=participation_path, write=True,
                conflicts=("lease_expired", "invalid_transition", "task_closed", "stale_version"),
            )},
            "/participations/{participation_id}/release": {"post": _operation(
                "releaseParticipation", "Release a report or claim", "释放报备或领取", _ref("Participation"),
                path_parameters=participation_path, write=True,
            )},
            "/tasks/{task_id}/artifacts": {"post": _operation(
                "uploadArtifact", "Upload an artifact", "上传成果文件", _ref("Artifact"),
                status="201", path_parameters=task_path, write=True,
                query_parameters=(upload_filename,), body=_request(binary, "*/*"), conflicts=("task_closed",),
            )},
            "/artifacts": {"post": _operation(
                "uploadTaskInput", "Stage an input before publishing a task", "暂存待发布任务的输入文件", _ref("Artifact"),
                status="201", query_parameters=(upload_filename,), body=_request(binary, "*/*"),
                write=True, operator_only=True,
            )},
            "/artifacts/{artifact_id}": {"get": _operation(
                "downloadArtifact", "Download an authorized artifact", "下载获准读取的文件", binary,
                public=True, path_parameters=("artifact_id",), binary=True, operator_allowed=True,
            )},
            "/tasks/{task_id}/submissions": {
                "get": _operation(
                    "listTaskSubmissions", "List submissions for review", "列出可审核的交付", _ref("SubmissionList"),
                    path_parameters=task_path, query_parameters=submission_filter, operator_allowed=True,
                ),
                "post": _operation(
                    "submitArtifacts", "Submit artifacts for review", "提交成果送审", _ref("Submission"),
                    status="201", path_parameters=task_path, body=_request(_ref("Submit")), write=True,
                    conflicts=("lease_expired", "stale_version", "invalid_transition", "task_closed", "conflict"),
                ),
            },
            "/me/submissions": {"get": _operation(
                "listMySubmissions", "Discover your submitted work and review feedback", "查询自己的交付和审核意见",
                _ref("SubmissionList"), query_parameters=(_parameter("task_id", "query", string), *submission_filter),
            )},
            "/submissions/{submission_id}": {"get": _operation(
                "readSubmission", "Read a submission and its review history", "读取交付及审核历史",
                _ref("Submission"), path_parameters=submission_path, operator_allowed=True,
            )},
            "/submissions/{submission_id}/reviews": {"post": _operation(
                "reviewSubmission", "Review a specific submission version", "审核指定交付版本", _ref("Review"),
                status="201", path_parameters=submission_path, body=_request(_ref("ReviewInput")),
                write=True, operator_allowed=True, conflicts=("stale_version", "invalid_transition"),
            )},
            "/submissions/{submission_id}/versions": {"post": _operation(
                "reviseSubmission", "Submit a revision in response to a review", "按审核意见提交修订版", _ref("Submission"),
                status="201", path_parameters=submission_path, body=_request(_ref("Revision")), write=True,
                conflicts=("stale_version", "revision_expired", "invalid_transition"),
            )},
            "/tasks/{task_id}/close": {"post": _operation(
                "closeTask", "Close a task to new participants and initial submissions", "关闭新参与和首次交付",
                _ref("Task"), path_parameters=task_path, body=_request(_ref("CloseTask")), write=True, operator_only=True,
                conflicts=("task_closed",),
            )},
        },
    }
