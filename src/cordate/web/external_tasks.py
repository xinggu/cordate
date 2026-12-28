"""Public task routes and project-scoped external credentials."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import secrets

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.routing import APIRoute

from ..auth import token_hash
from ..errors import ResearchError
from ..external_tasks import ExternalMutationRejected, ExternalTasks
from ..util import await_owned, canonical_json, new_id, utc_now
from .external_openapi import EXTERNAL_API_PREFIX, external_openapi


CREDENTIALS = "auth_external_credential"
IDENTITIES = "auth_external_identity"
OPERATOR = {"actor_id": "operator", "role": "operator"}
ALLOWED_MIME = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+")
KEY = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~:/=-]{1,128}")
ERROR_STATUS = {
    "unauthorized": 401,
    "forbidden": 403,
    "permission_denied": 403,
    "not_found": 404,
    "not_found_or_not_visible": 404,
    "claim_taken": 409,
    "conflict": 409,
    "idempotency_conflict": 409,
    "invalid_transition": 409,
    "lease_expired": 409,
    "revision_expired": 409,
    "stale_version": 409,
    "task_closed": 409,
    "too_large": 413,
    "state_not_ready": 503,
}


class ExternalRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except ResearchError as error:
                status = ERROR_STATUS.get(error.code, 422)
                headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
                return JSONResponse({"error": error.to_dict()}, status_code=status, headers=headers)
            except RequestValidationError:
                return JSONResponse({"error": {
                    "code": "invalid_arguments", "message": "A required path or query parameter is missing or invalid",
                }}, status_code=422)

        return handle


def _public_credential(record):
    return {key: value for key, value in record.items() if key != "token_hash"}


def _credential(store, token):
    credential, separator, secret = token.partition(".")
    saved = store.get_local(CREDENTIALS, credential) if separator and secret else None
    if not saved or not secrets.compare_digest(saved["token_hash"], token_hash(token)):
        raise ResearchError("unauthorized", "A valid external credential is required")
    return _public_credential(saved)


def _issue(store, data):
    name, role, actor_id = data.get("name"), data.get("role"), data.get("actor_id")
    if (not isinstance(name, str) or not name.strip() or len(name) > 128
            or any(ord(char) < 32 for char in name) or role not in ("contributor", "reviewer")
            or actor_id is not None and not isinstance(actor_id, str)):
        raise ResearchError("invalid_credential", "A display name and a contributor or reviewer role are required")
    name = name.strip()
    if actor_id is not None:
        identity = store.get_local(IDENTITIES, actor_id)
        if identity is None or identity["role"] != role:
            raise ResearchError("not_found", "External identity is unavailable for this role")
        if identity["name"] != name:
            raise ResearchError("invalid_credential", "Use the existing identity's display name")
    else:
        actor_id = new_id("contributor" if role == "contributor" else "reviewer")
        store.put_local(IDENTITIES, actor_id, {"role": role, "name": name})
    credential_id = new_id("ct")
    token = credential_id + "." + secrets.token_urlsafe(32)
    result = {
        "credential_id": credential_id, "actor_id": actor_id, "name": name, "role": role,
        "created_at": utc_now(),
    }
    store.put_local(CREDENTIALS, credential_id, {**result, "token_hash": token_hash(token)})
    return {**result, "token": token}


async def _payload(request):
    def unique_object(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("Duplicate JSON keys")
        return value

    try:
        value = json.loads(await request.body(), object_pairs_hook=unique_object)
        canonical_json(value).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        raise ResearchError("invalid_json", "Request body must be valid JSON") from None
    if not isinstance(value, dict):
        raise ResearchError("invalid_json", "Request body must be an object")
    return value


def _request_id(request):
    value = request.headers.get("idempotency-key", "")
    if not KEY.fullmatch(value):
        raise ResearchError("invalid_idempotency_key", "A valid Idempotency-Key header is required")
    return value


def register_external_tasks(app, node, operator):
    router = APIRouter(prefix=EXTERNAL_API_PREFIX, route_class=ExternalRoute)
    html = Path(__file__).parent / "static" / "external-tasks.html"

    def service():
        if not node.started:
            raise ResearchError("state_not_ready", "The project state is starting")
        return ExternalTasks(node.state)

    def authorize(request, *roles):
        if "authorization" in request.headers or "x-workbench-session" in request.headers or roles:
            try:
                operator(request)
            except ResearchError as error:
                if error.code != "unauthorized":
                    raise
            else:
                if not roles or "operator" in roles:
                    return OPERATOR, None
                raise ResearchError("forbidden", "This operation requires a contribution or review identity")
            value = request.headers.get("authorization", "")
            if not value.startswith("Bearer ") or len(value) > 512:
                raise ResearchError("unauthorized", "Bearer authentication is required")
            token = value[7:]
            identity = _credential(service().store, token)
            if roles and identity["role"] not in roles:
                raise ResearchError("forbidden", "This operation is unavailable for this credential")
            return identity, token
        return {}, None

    async def call(access, action, *, write=False):
        def run():
            tasks = service()
            identity, token = access
            with tasks.store.transaction(immediate=write):
                if token:
                    _credential(tasks.store, token)
                try:
                    return action(tasks, identity)
                except ExternalMutationRejected as error:
                    rejected = error
            # Expected business rejections have a durable receipt. Other errors
            # still unwind the entire transaction, including credential checks.
            raise rejected

        return await await_owned(asyncio.create_task(asyncio.to_thread(run)))

    def reader(identity):
        return {
            "actor_id": identity.get("actor_id"),
            "operator": identity.get("role") in ("operator", "reviewer"),
        }

    @app.get("/external/tasks/", include_in_schema=False)
    async def page():
        return FileResponse(html, media_type="text/html")

    @router.get("/openapi.json")
    async def openapi(request: Request):
        description = external_openapi()
        description["servers"] = [{"url": request.scope.get("root_path", "") + EXTERNAL_API_PREFIX}]
        return description

    @router.get("/identity")
    async def identity(request: Request):
        principal, _ = authorize(request, "operator", "contributor", "reviewer")
        return principal

    @router.post("/credentials", status_code=201)
    async def issue_credential(request: Request):
        access = authorize(request, "operator")
        data = await _payload(request)
        return await call(access, lambda tasks, identity: _issue(tasks.store, data), write=True)

    @router.get("/credentials")
    async def list_credentials(request: Request):
        access = authorize(request, "operator")
        return await call(access, lambda tasks, identity: {"items": [
            _public_credential(row) for row in tasks.store.list_local(CREDENTIALS).values()
        ]})

    @router.delete("/credentials/{credential_id}", status_code=204)
    async def revoke_credential(credential_id: str, request: Request):
        access = authorize(request, "operator")
        await call(access, lambda tasks, identity: tasks.store.delete_local(CREDENTIALS, credential_id), write=True)
        return Response(status_code=204)

    @router.get("/tasks")
    async def list_tasks(
        request: Request, project_id: str | None = None, status: str | None = None,
        participation_mode: str | None = None, visibility: str | None = None,
        available: bool | None = None, limit: int = Query(50, ge=1, le=100),
        cursor: str = Query("", max_length=160),
    ):
        access = authorize(request)

        def read(tasks, identity):
            if project_id is not None and project_id != tasks.project_id:
                return {"items": [], "next_cursor": None}
            params = {key: value for key, value in {
                "status": status, "participation_mode": participation_mode, "visibility": visibility,
                "available": available, "limit": limit, "cursor": cursor,
            }.items() if value is not None}
            return tasks.list_tasks(**reader(identity), params=params)

        return await call(access, read)

    @router.get("/tasks/{task_id}")
    async def get_task(task_id: str, request: Request):
        return await call(authorize(request), lambda tasks, identity: tasks.get_task(task_id, **reader(identity)))

    @router.post("/tasks", status_code=201)
    async def publish_task(request: Request):
        access = authorize(request, "operator")
        key = _request_id(request)
        data = await _payload(request)
        return await call(access, lambda tasks, identity: tasks.publish_task(data, request_id=key), write=True)

    @router.post("/tasks/{task_id}/close")
    async def close_task(task_id: str, request: Request):
        access = authorize(request, "operator")
        key = _request_id(request)
        data = await _payload(request)
        return await call(access, lambda tasks, identity: tasks.close_task(task_id, data, request_id=key), write=True)

    @router.post("/tasks/{task_id}/participations", status_code=201)
    async def participate(task_id: str, request: Request):
        access = authorize(request, "contributor")
        key = _request_id(request)
        data = await _payload(request)
        return await call(access, lambda tasks, identity: tasks.participate(
            task_id, identity["actor_id"], data, request_id=key), write=True)

    @router.post("/participations/{participation_id}/renew")
    async def renew(participation_id: str, request: Request):
        access = authorize(request, "contributor")
        key = _request_id(request)
        return await call(access, lambda tasks, identity: tasks.renew(
            participation_id, identity["actor_id"], request_id=key), write=True)

    @router.post("/participations/{participation_id}/release")
    async def release(participation_id: str, request: Request):
        access = authorize(request, "contributor")
        key = _request_id(request)
        return await call(access, lambda tasks, identity: tasks.release(
            participation_id, identity["actor_id"], request_id=key), write=True)

    async def upload(request, filename, task_id, role):
        access = authorize(request, role)
        key = _request_id(request)
        mime = request.headers.get("content-type", "application/octet-stream").split(";", 1)[0].strip().lower()
        if len(mime) > 200 or not ALLOWED_MIME.fullmatch(mime):
            raise ResearchError("invalid_content", "A valid file Content-Type is required")
        data = await request.body()
        return await call(access, lambda tasks, identity: tasks.upload(
            task_id, identity["actor_id"], data, filename, mime, request_id=key,
            operator=role == "operator"), write=True)

    @router.post("/artifacts", status_code=201)
    async def upload_input(request: Request, filename: str = Query(..., min_length=1, max_length=240)):
        return await upload(request, filename, None, "operator")

    @router.post("/tasks/{task_id}/artifacts", status_code=201)
    async def upload_artifact(
        task_id: str, request: Request, filename: str = Query(..., min_length=1, max_length=240),
    ):
        return await upload(request, filename, task_id, "contributor")

    @router.get("/artifacts/{artifact_id}")
    async def download(artifact_id: str, request: Request):
        path, mime, name = await call(authorize(request), lambda tasks, identity: tasks.resolve_attachment(
            artifact_id, actor_id=identity.get("actor_id"), operator=identity.get("role") == "operator",
            reviewer=identity.get("role") == "reviewer"))
        return FileResponse(path, media_type=mime, filename=name)

    @router.post("/tasks/{task_id}/submissions", status_code=201)
    async def submit(task_id: str, request: Request):
        access = authorize(request, "contributor")
        key = _request_id(request)
        data = await _payload(request)
        return await call(access, lambda tasks, identity: tasks.submit(
            task_id, identity["actor_id"], data, request_id=key), write=True)

    @router.get("/me/submissions")
    async def my_submissions(
        request: Request, status: str | None = None, task_id: str | None = None,
        limit: int = Query(50, ge=1, le=100), cursor: str = Query("", max_length=160),
    ):
        access = authorize(request, "contributor")
        return await call(access, lambda tasks, identity: tasks.list_submissions(
            task_id=task_id, actor_id=identity["actor_id"], status=status, limit=limit, cursor=cursor))

    @router.get("/tasks/{task_id}/submissions")
    async def task_submissions(
        task_id: str, request: Request, status: str | None = None,
        limit: int = Query(50, ge=1, le=100), cursor: str = Query("", max_length=160),
    ):
        access = authorize(request, "operator", "reviewer")
        return await call(access, lambda tasks, identity: tasks.list_submissions(
            task_id=task_id, status=status, limit=limit, cursor=cursor, **reader(identity)))

    @router.get("/submissions/{submission_id}")
    async def get_submission(submission_id: str, request: Request):
        access = authorize(request, "operator", "reviewer", "contributor")
        return await call(access, lambda tasks, identity: tasks.get_submission(submission_id, **reader(identity)))

    @router.post("/submissions/{submission_id}/reviews", status_code=201)
    async def review(submission_id: str, request: Request):
        access = authorize(request, "operator", "reviewer")
        key = _request_id(request)
        data = await _payload(request)
        return await call(access, lambda tasks, identity: tasks.review(
            submission_id, data, request_id=key, actor_id=identity["actor_id"]), write=True)

    @router.post("/submissions/{submission_id}/versions", status_code=201)
    async def revise(submission_id: str, request: Request):
        access = authorize(request, "contributor")
        key = _request_id(request)
        data = await _payload(request)
        return await call(access, lambda tasks, identity: tasks.revise(
            submission_id, identity["actor_id"], data, request_id=key), write=True)

    app.include_router(router)
