"""Small HTTPS client and optional stdio MCP adapter for external task desks."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .errors import ResearchError
from .util import canonical_json


PREFIX = "/api/external/v1"
MAX_FILE_BYTES = 32 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ExternalClient:
    def __init__(self, url, token="", *, timeout=30):
        from .cli import _secure_url

        _secure_url(url)
        base = url.rstrip("/")
        self.base = base if base.endswith(PREFIX) else base + PREFIX
        self.token = token
        self.timeout = timeout
        self.opener = build_opener(_NoRedirect())

    def request(self, path, method="GET", *, data=None, body=None, mime=None, key=None, binary=False):
        parsed = urlsplit(path)
        decoded = unquote(parsed.path)
        if (not parsed.path.startswith("/") or parsed.path.startswith("//") or parsed.scheme or parsed.netloc
                or parsed.fragment or "\\" in decoded or {"..", "."}.intersection(decoded.split("/"))):
            raise ResearchError("invalid_path", "Use a path relative to the Cordate external task API")
        headers = {"Accept": "application/octet-stream" if binary else "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if key is not None:
            headers["Idempotency-Key"] = key
        if data is not None:
            body, mime = canonical_json(data).encode("utf-8"), "application/json"
        if mime:
            headers["Content-Type"] = mime
        request = Request(self.base + path, data=body, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                content = response.read()
        except HTTPError as exc:
            with exc:
                try:
                    error = json.load(exc).get("error", {})
                except (AttributeError, ValueError):
                    error = {}
            raise ResearchError(
                error.get("code", "http_error"), error.get("message", f"HTTP {exc.code}"), error.get("details")
            ) from None
        except (URLError, TimeoutError, OSError) as exc:
            raise ResearchError(
                "external_connection_failed",
                "Connection failed. If this was a write, retry with the original idempotency key.",
            ) from exc
        if binary or not content:
            return content if binary else None
        try:
            return json.loads(content)
        except ValueError as exc:
            raise ResearchError("invalid_response", "The server returned an incomplete or invalid response") from exc

    def upload(self, task_id, filename: Path, key, media_type=None):
        prefix = "/tasks/" + quote(task_id, safe="") if task_id else ""
        mime = media_type or mimetypes.guess_type(filename.name)[0] or "application/octet-stream"
        with filename.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ResearchError("too_large", "External artifacts are limited to 32 MiB per file")
        return self.request(
            prefix + "/artifacts?" + urlencode({"filename": filename.name}),
            "POST", body=data, mime=mime, key=key,
        )

    def download(self, artifact_id, destination: Path):
        data = self.request("/artifacts/" + quote(artifact_id, safe=""), binary=True)
        with destination.open("xb") as stream:
            stream.write(data)
        return {"path": str(destination), "size": len(data)}


def add_arguments(parser, text):
    parser.add_argument("--url", required=True, help=text("项目 URL 或外部接口 URL", "Project or external API URL"))
    parser.add_argument("--token-file", type=Path, help=text("读取访问令牌的私有文件", "Read a token from a private file"))
    commands = parser.add_subparsers(dest="external_command", required=True)
    commands.add_parser("mcp", help=text("启动外部任务 stdio MCP", "Start the external-task stdio MCP"))
    get = commands.add_parser("get", help=text("读取外部任务接口", "Read an external task API endpoint"))
    get.add_argument("path")
    post = commands.add_parser("post", help=text("提交一条 JSON 写请求", "Submit a JSON write request"))
    post.add_argument("path")
    post.add_argument("--json", type=Path, help=text("JSON 请求文件", "JSON request file"))
    post.add_argument("--key", required=True, help=text("重试时沿用的幂等键", "Idempotency key to reuse when retrying"))
    upload = commands.add_parser("upload", help=text("上传文件", "Upload an artifact"))
    upload.add_argument("file", type=Path)
    upload.add_argument("--task", help=text("交付所属任务 ID", "Task ID for this deliverable"))
    upload.add_argument("--media-type")
    upload.add_argument("--key", required=True)
    download = commands.add_parser("download", help=text("下载文件", "Download an artifact"))
    download.add_argument("artifact_id")
    download.add_argument("destination", type=Path)


def run(args, text):
    token = args.token_file.read_text(encoding="utf-8").strip() if args.token_file else ""
    client = ExternalClient(args.url, token)
    command = args.external_command
    if command == "get":
        return client.request(args.path)
    if command == "post":
        data = json.loads(args.json.read_text(encoding="utf-8")) if args.json else None
        return client.request(args.path, "POST", data=data, key=args.key)
    if command == "upload":
        return client.upload(args.task, args.file, args.key, args.media_type)
    if command == "download":
        return client.download(args.artifact_id, args.destination)
    build_mcp(client, text).run()


def build_mcp(client, text):
    from mcp.server.fastmcp import FastMCP

    server = FastMCP(text("Cordate 外部任务", "Cordate External Tasks"))

    def get(path, **filters):
        query = urlencode({key: value for key, value in filters.items() if value is not None})
        return client.request(path + ("?" + query if query else ""))

    def post(path, key, **data):
        return client.request(path, "POST", data=data or None, key=key)

    def task(task_id):
        return "/tasks/" + quote(task_id, safe="")

    def submission(submission_id):
        return "/submissions/" + quote(submission_id, safe="")

    def participation(participation_id):
        return "/participations/" + quote(participation_id, safe="")

    @server.tool(description=text("列出可见科研任务。", "List visible research tasks."))
    def list_tasks(status: str | None = None, participation_mode: str | None = None, cursor: str | None = None) -> dict:
        return get("/tasks", status=status, participation_mode=participation_mode, cursor=cursor)

    @server.tool(description=text("读取任务包和冻结版本。", "Read a task packet and its frozen revision."))
    def get_task(task_id: str) -> dict:
        return get(task(task_id))

    @server.tool(description=text("报备或独占领取，重试时复用 key。", "Report or claim work. Reuse key if retrying."))
    def start_work(task_id: str, task_revision: str, key: str) -> dict:
        return post(task(task_id) + "/participations", key, task_revision=task_revision)

    @server.tool(description=text("续期报备或领取。", "Renew a report or claim."))
    def renew_work(participation_id: str, key: str) -> dict:
        return post(participation(participation_id) + "/renew", key)

    @server.tool(description=text("释放报备或领取。", "Release a report or claim."))
    def release_work(participation_id: str, key: str) -> dict:
        return post(participation(participation_id) + "/release", key)

    @server.tool(description=text("上传运行环境中的文件。", "Upload a file from the agent's environment."))
    def upload_artifact(task_id: str, filename: str, media_type: str, key: str) -> dict:
        return client.upload(task_id, Path(filename), key, media_type)

    @server.tool(description=text("把获授权的文件保存到新路径。", "Save an authorized artifact to a new local path."))
    def download_artifact(artifact_id: str, destination: str) -> dict:
        return client.download(artifact_id, Path(destination))

    @server.tool(description=text("交付已上传的成果。", "Submit previously uploaded artifacts."))
    def submit_result(
        task_id: str, task_revision: str, artifacts: list[dict[str, str]], key: str,
        participation_id: str | None = None,
    ) -> dict:
        data = {"task_revision": task_revision, "artifacts": artifacts}
        if participation_id is not None:
            data["participation_id"] = participation_id
        return post(task(task_id) + "/submissions", key, **data)

    @server.tool(description=text("查看自己的成果及待修状态。", "List your submissions and find requested revisions."))
    def list_my_submissions(status: str | None = None, cursor: str | None = None) -> dict:
        return get("/me/submissions", status=status, cursor=cursor)

    @server.tool(description=text("查看交付版本及审核意见。", "Read submission versions and review feedback."))
    def get_submission(submission_id: str) -> dict:
        return get(submission(submission_id))

    @server.tool(description=text("根据审核意见提交修订稿。", "Submit a revision responding to a review."))
    def revise_result(
        submission_id: str, base_version: int, review_id: str,
        change_summary: str, artifacts: list[dict[str, str]], key: str,
    ) -> dict:
        return post(submission(submission_id) + "/versions", key, base_version=base_version,
                    review_id=review_id, change_summary=change_summary, artifacts=artifacts)

    @server.tool(description=text("列出获授权的任务交付。", "List submissions you are authorized to review."))
    def list_task_submissions(task_id: str, status: str | None = None, cursor: str | None = None) -> dict:
        return get(task(task_id) + "/submissions", status=status, cursor=cursor)

    @server.tool(description=text("审核指定稿件版本。", "Review the specified submission version."))
    def review_result(
        submission_id: str, version: int, decision: str, comments: list[dict[str, str]], key: str,
    ) -> dict:
        return post(submission(submission_id) + "/reviews", key, version=version, decision=decision, comments=comments)

    return server
