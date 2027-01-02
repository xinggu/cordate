"""Authenticated operator HTTP API and execution-scoped MCP tools.

MCP uses JSON responses over Streamable HTTP; no permanent conversation store.
Controller credentials are deliberately never accepted by model tool endpoints.
"""

from __future__ import annotations
import asyncio
from collections import Counter
from contextlib import asynccontextmanager, nullcontext
from copy import copy
import json
from pathlib import Path
import re
import secrets
import tempfile
from typing import Literal
from urllib.parse import quote, urlsplit
import yaml

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .local_session import is_owner_browser, register_browser_sessions
from .boundaries import RequestBoundaries, RequestTooLarge, body_limit_response
from . import materials, projects
from .read_tasks import cancellable_sql, workbench_read
from .onboarding import project_list as list_home_projects, register_project_actions
from ..config import agent_profiles
from ..auth import token_hash
from ..coordinator import dispatch_research_task
from ..errors import ResearchError
from ..models import Principal
from ..config.loader import FILE_MATERIAL_KINDS, group_enabled, SCHEME_NAME, LEGACY_PROBLEM_PATHS, material_switches, set_material_switches, yaml_bytes
from ..shared_folder import io as folder_io, relative_path
from .. import shared_workspace
from ..util import await_owned, canonical_json, digest, new_id

PROTOCOLS = ("2025-06-18", "2025-03-26")


def _bearer(request: Request) -> str:
    value = request.headers.get("authorization", "")
    if not value.startswith("Bearer "):
        raise ResearchError("unauthorized", "Bearer authentication is required")
    return value[7:]


def create_app(
    node, *, manage_lifecycle: bool = True, allowed_origins: list[str] | None = None,
    local_view: bool = False, spaces=None,
) -> FastAPI:
    from .spaces import ProjectSpaces
    primary_app = spaces is None
    if primary_app:
        spaces = ProjectSpaces(node)
    def wake_bound_host(target):
        import sys
        if sys.platform!="darwin" or not local_view or not target.auto_drive:
            return
        from ..desktop_plugin import activate_bound_host
        key=spaces.key_for(target) if spaces.catalog() else None
        suffix="/s/"+quote(key,safe="") if key and key!=spaces.catalog()["primary"] else ""
        activate_bound_host(target,f"{endpoint.scheme}://{endpoint.netloc}"+suffix)

    @asynccontextmanager
    async def lifespan(app):
        if manage_lifecycle:
            if not node.started:
                from ..network_card import require_open
                await asyncio.to_thread(require_open,node.root)
            await node.start()
        try:
            if primary_app:
                await spaces.start()
                catalog=spaces.catalog()
                if catalog and catalog["execution"]["mode"]!="idle":
                    wake_bound_host(await spaces.get(catalog["execution"]["space"]))
                elif not catalog:
                    wake_bound_host(node)
            listing = projects.advertise(node, f"{endpoint.scheme}://{endpoint.netloc}") if local_view else nullcontext()
            with listing as refresh_listing:
                app.state.refresh_listing = refresh_listing
                yield
        finally:
            if primary_app:
                await spaces.close()
            if manage_lifecycle:
                await node.close()

    app = FastAPI(
        title="Cordate",
        version="0.21.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    static = Path(__file__).parent / "static"
    endpoint = urlsplit(node.mcp_endpoint or "http://127.0.0.1:8765/mcp")
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    origins = set(allowed_origins or []) | {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
        f"{endpoint.scheme}://{endpoint.netloc}",
    }
    local_hosts = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}

    app.add_middleware(RequestBoundaries, origins=origins)

    @app.exception_handler(RequestTooLarge)
    async def body_too_large(request, exc):
        return body_limit_response(exc.limit)

    @app.exception_handler(ResearchError)
    async def domain_error(request, exc):
        if not local_view and exc.code=="node_profile_required":
            exc=ResearchError(exc.code,exc.message,{**exc.details,"defaults":{}})
        status = (
            401
            if exc.code == "unauthorized"
            else (
                403
                if exc.code in {"permission_denied", "forbidden"}
                else 507 if exc.code == "insufficient_storage"
                else 503 if exc.code in {"node_info_unavailable", "node_info_changed"}
                else 409 if exc.code in {"version_conflict", "conflict"} else 400
            )
        )
        return JSONResponse(
            {"error": exc.to_dict()},
            status_code=status,
            headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
        )

    def operator(request):
        if "authorization" in request.headers:
            return spaces.primary.auth.authenticate(_bearer(request), "operator")
        if browser_identity(request):
            return {"kind": "user", "subject_id": "operator"}
        raise ResearchError("unauthorized", "Operator authentication required")

    def check_local_view(request, *, login_entry=False):
        if (
            not local_view
            or not request.client
            or request.client.host not in {"127.0.0.1", "::1"}
            or request.headers.get("host", "").lower() not in local_hosts
            or (not login_entry and request.headers.get("sec-fetch-site") == "cross-site")
            or any(h in {"forwarded", "via", "x-real-ip"} or h.startswith("x-forwarded-")
                   for h in request.headers)
        ):
            raise ResearchError("unauthorized", "Operator authentication required")

    def host(request):
        return node.auth.authenticate(_bearer(request), "host")

    def execution(request):
        return node.auth.authenticate(_bearer(request), "execution")

    async def body(request):
        try:
            value = await request.json()
        except (ValueError, UnicodeError):
            raise ResearchError("invalid_json", "Request body must be valid JSON")
        if not isinstance(value, dict):
            raise ResearchError("invalid_json", "Request body must be an object")
        return value

    @app.get("/")
    async def index():
        if primary_app:
            from .home import landing_page
            return landing_page(node=True)
        return FileResponse(static / "index.html", media_type="text/html")

    @app.get("/project/")
    async def project_workspace():
        return FileResponse(static / "index.html", media_type="text/html")

    @app.get("/open")
    async def open_workspace(setup: bool = False):
        section = "config/groups" if setup else "overview"
        catalog = spaces.catalog()
        if catalog and catalog["execution"]["space"] != catalog["primary"]:
            key = quote(catalog["execution"]["space"],safe="")
            return RedirectResponse(f"/s/{key}/#{section}",status_code=303)
        return RedirectResponse(f"/project/#{section}",status_code=303)

    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/health")
    async def health():
        return {"service": "cordate", "started": node.started}

    browser_identity = register_browser_sessions(app, port, check_local_view, lambda *args: is_owner_browser(*args))
    from .external_tasks import register_external_tasks
    register_external_tasks(app, node, operator)

    from .members import WorkbenchMembers
    member_directory = WorkbenchMembers(node)

    @app.get("/api/view/status")
    async def local_status(request: Request, local_only: bool = False, include_instances: bool = True):
        check_local_view(request)
        instances = [
            {key: item.get(key) for key in (
                "instance_id", "role_id", "group_id", "cycles", "status", "task_ref", "step_index",
                "next_run_at",
            )}
            for item in (node.runtime.list_instances(include_history=False) if include_instances else ()) if item.get("slot") is not None
        ]
        control = await node.state.control_snapshot("project", "budget")
        selected = None
        if local_only and node.network:
            entries = node.network.membership_snapshot().view.get("members", {})
            local = node.config.node_id
            selected = {local: entries[local]} if local in entries else {}
        return {
            "project_id": node.config.project_id,
            "project_name": node.config.project.get("name") or node.config.project_id,
            "member_profiles": node.network.member_profiles(selected) if node.network else node.member_profiles(),
            "member_presence": node.network.presence(selected) if node.network else {node.config.node_id: "online"},
            "node_id": node.config.node_id,
            "state": {"ready": node.state.ready, "blocked_reason": node.state.blocked_reason},
            "runtime": {"budget": {k: control["budget"].get(k) for k in ("used_tokens", "reserved_tokens")}},
            "version": node.config.version,
            "project_status": control["project"]["status"],
            "instances": instances,
        }

    def workbench_reader(request):
        if request.headers.get("authorization") or request.headers.get("x-workbench-session"):
            operator(request)
        else:
            check_local_view(request)

    def workbench_task_principal(request):
        if request.headers.get("authorization") or request.headers.get("x-workbench-session"):
            return node.operator()
        return Principal(
            node.config.project_id,
            node.config.node_id,
            "",
            kind="user",
            subject_id="local-viewer",
            permission_layers=({"read": {name: {} for name in node.config.states}},),
        )

    @app.get("/api/workbench/tasks")
    async def workbench_tasks(
        request: Request,
        q: str = Query("", max_length=200),
        status: str | None = Query(None, max_length=300),
        kind: str | None = Query(None, max_length=64),
        role: str | None = Query(None, max_length=128),
        dispatch_mode: str | None = Query(None, max_length=64),
        eligibility: str | None = Query(None, max_length=64),
        workflow_kind: str | None = Query(None, max_length=128),
        task_type: str | None = Query(None, max_length=128),
        stage: str | None = Query(None, max_length=128),
        priority: str | None = Query(None, max_length=16),
        latest_only: bool = False,
        cursor: str | None = Query(None, max_length=4096),
        limit: int = Query(30, ge=1, le=100),
    ):
        workbench_reader(request)
        principal = workbench_task_principal(request)
        from ..task_center import task_center_page
        return await workbench_read(
            request,
            task_center_page,
            node.state,
            node.runtime,
            principal=principal,
            status=status or None,
            kind=kind or None,
            role=role or None,
            dispatch_mode=dispatch_mode or None,
            eligibility=eligibility or None,
            workflow_kind=workflow_kind or None,
            task_type=task_type or None,
            stage=stage or None,
            priority=priority or None,
            latest_only=latest_only,
            q=q,
            cursor=cursor or None,
            limit=limit,
        )

    @app.post("/api/workbench/tasks/eligibility-preview")
    async def workbench_task_eligibility_preview(request: Request):
        operator(request)
        data = await body(request)
        from .. import task_requirements
        from ..task_center import eligibility_preview
        raw = (
            data["requirements"]
            if set(data) == {"requirements"} and isinstance(data["requirements"], dict)
            else data
        )
        allowed = set(getattr(task_requirements, "REQUIREMENT_FIELDS", (
            "required_capabilities",
            "allowed_roles",
            "allowed_models",
            "allowed_executors",
            "dispatch_mode",
        )))
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise ResearchError(
                "invalid_task_requirements",
                "未知的资格条件字段",
                {"fields": unknown},
            )
        requirements = task_requirements.requirements_from_record({"domain": raw})
        return await workbench_read(
            request,
            eligibility_preview,
            node.state,
            node.runtime,
            requirements=requirements,
        )

    @app.get("/api/workbench/tasks/{task_id}")
    async def workbench_task_detail(task_id: str, request: Request):
        workbench_reader(request)
        principal = workbench_task_principal(request)
        from ..task_center import task_center_detail
        try:
            return await workbench_read(
                request,
                task_center_detail,
                node.state,
                node.runtime,
                principal=principal,
                task_id=task_id,
            )
        except ResearchError as exc:
            if exc.code in {"not_found", "not_found_or_not_visible"}:
                return JSONResponse({"error": exc.to_dict()}, status_code=404)
            raise

    @app.post("/api/coordinator/tasks/dispatch")
    async def coordinator_task_dispatch(request: Request):
        operator(request)
        data = await body(request)
        operation_id = request.headers.get("x-operation-id") or new_id("coordinator")
        return await dispatch_research_task(node, data, operation_id=operation_id)

    def file_browser_local(request):
        try:
            check_local_view(request)
        except ResearchError:
            return False
        return True

    def file_material(request, material, *, write=False):
        workbench_reader(request)
        schema = node.config.states.get(material, {})
        if schema.get("kind") not in FILE_MATERIAL_KINDS or not schema.get("show_in_web", True):
            raise ResearchError("not_found_or_not_visible", "找不到这份文件材料")
        folder = node.file_folder(material)
        authenticated = bool(request.headers.get("authorization") or request.headers.get("x-workbench-session"))
        if folder.private_files:
            check_local_view(request)
        if write or folder.private_files:
            operator(request)
        principal = folder.principal() if authenticated else Principal(
            node.config.project_id, node.config.node_id, "", kind="user", subject_id="local-viewer",
            permission_layers=({"read": {material: {}}},),
        )
        acl = node.state._guard(principal, not write and node.state.cached_access("state.query", {"material":material}))
        acl.specs("read", material)
        if write:
            acl.specs("write", material, "append")
        return folder, principal

    @app.get("/api/workbench/projects")
    async def project_list(request: Request):
        if local_view:
            check_local_view(request)
            return {"items": await asyncio.to_thread(list_home_projects)}
        operator(request)
        return {"items": []}

    def library_owner():
        return digest([str(spaces.root.resolve()), spaces.primary.config.project_id, spaces.primary.config.node_id])

    def library_scope(request):
        operator(request)
        if local_view:
            check_local_view(request)
            return None
        return library_owner()

    @app.get("/api/spaces")
    async def list_spaces(request: Request):
        workbench_reader(request)
        catalog = spaces.catalog()
        if not catalog:
            return {"managed":False}
        return {**catalog, "managed": True, "view": spaces.key_for(node), "can_drive": node.auto_drive}

    @app.post("/api/spaces/initial-progress")
    async def set_initial_progress(request:Request):
        operator(request)
        if not spaces.catalog():raise ResearchError("workspace_required","请先迁移课题目录")
        data=await body(request)
        if (data.keys()-{"source","activate","expected"} or type(data.get("activate",False))!=bool
                or not ("source" in data or data.get("activate"))):
            raise ResearchError("invalid_progress","请选择初始输入或启动智能体配置")
        result=await spaces.initial_input(node,data)
        if data.get("activate"):
            wake_bound_host(node)
        return result

    @app.get("/api/spaces/progress")
    async def progress_versions(request:Request, before:str=Query("",max_length=150)):
        workbench_reader(request)
        from ..progress import versions
        return await asyncio.to_thread(versions,spaces.root,before)

    @app.get("/api/spaces/progress/{version}")
    async def progress_view(version:str, request:Request, action:str="inventory", material:str="",
                            id:str="", q:str=Query("",max_length=300), after:str="", offset:int=Query(0,ge=0),
                            limit:int=Query(20,ge=1,le=50)):
        workbench_reader(request)
        from ..progress import read
        return await asyncio.to_thread(read,spaces.root,version,dict(action=action,material=material,id=id,
                                      q=q,after=after,offset=offset,limit=limit), for_web=True)

    @app.post("/api/spaces/adopt")
    async def adopt_space(request: Request):
        scope=library_scope(request)
        if not spaces.catalog():raise ResearchError("workspace_required","请先迁移课题目录")
        data=await body(request)
        key=await spaces.add(data.get("template"),data.get("model"),data.get("executor"),scope)
        return {"key":key}

    @app.post("/api/spaces/activate")
    async def activate_space(request: Request):
        operator(request)
        key=(await body(request)).get("space")
        from ..network_card import require
        from ..spaces import profile_path
        await asyncio.to_thread(require,profile_path(spaces.root,key))
        target=await spaces.get(key)
        await target.sync_file_folders()
        async with spaces.lock:
            return spaces.switch({"space":spaces.key_for(target),"mode":"continuous"})

    from .library import register_library
    register_library(app, library_scope, library_owner, node=node)
    if primary_app:
        from .home import register_public_info
        register_public_info(app)
        def local_project_access(request):
            if not local_view:
                raise ResearchError("forbidden", "请从本机工作台首页创建或加入项目，节点会在本机启动。")
            check_local_view(request)
            return library_scope(request)
        register_project_actions(app, local_project_access)

    described_config = None
    profile_details = None
    runtime_details = None

    @app.post("/api/workbench/node-profile")
    async def update_node_profile(request: Request):
        operator(request)
        data = await body(request)
        if set(data) != {"profile", "expected"}:
            raise ResearchError("invalid_profile", "请提交节点资料")
        async with spaces.lock:
            default = node.config.deployment.get("node_profile", {})
            profile = await await_owned(asyncio.create_task(asyncio.to_thread(
                node.node_info.update, data["profile"], expected=data["expected"], default=default
            )))
            return {"profile":profile}

    @app.get("/api/workbench/members")
    async def workbench_members(request: Request, after: str = Query("", max_length=128),
                                q: str = Query("", max_length=512), known: str = Query("", max_length=64)):
        workbench_reader(request)
        return member_directory.page(after, q, known)

    @app.post("/api/workbench/member-names")
    async def workbench_member_names(request: Request):
        workbench_reader(request)
        ids = (await body(request)).get("ids")
        if not isinstance(ids, list) or len(ids) > 128 or not all(isinstance(i, str) and len(i) <= 128 for i in ids):
            raise ResearchError("invalid_arguments", "一次最多查询 128 个节点名称")
        member_directory.refresh()
        return {"names": {i: member_directory.labels[i] for i in ids if i in member_directory.labels},
                "version": member_directory.version}

    @app.get("/api/workbench/summary")
    async def workbench_summary(request: Request, local_only: bool = False):
        nonlocal described_config, profile_details, runtime_details
        workbench_reader(request)
        if refresh_listing := getattr(app.state, "refresh_listing", None):
            refresh_listing()
        control = await node.state.control_snapshot("project", "budget")
        if node.config is not described_config:
            profile_details = agent_profiles.active_profile(node.config)
            runtime_details = agent_profiles.runtime_summary(node.config.raw, include_groups=False)
            described_config = node.config
        own = member_directory.refresh()
        local = node.config.node_id
        selected = member_directory.membership.view.get("members", {}) if node.network else None
        profiles = {local: own} if local_only or not node.network else node.network.member_profiles(selected, own=own)
        names = member_directory.labels
        if local_only:
            names = {local: names[local]} if local in names else {}
            if selected is not None:
                selected = {local: selected[local]} if local in selected else {}
        state = {"ready":node.state.ready,"blocked_reason":node.state.blocked_reason,
                 "publication_paused":bool(control["project"].get("publication_pause")),
                 "materials_readable":node.state.ready or node.state.cached_access("state.describe",{})}
        if request.headers.get("authorization") or request.headers.get("x-workbench-session"):
            from .instances import current_driver_blocks
            blocks = current_driver_blocks(node.store, first_only=True)
            state["dispatch_error"] = node.driver_error or node._reconcile_error or (blocks[0] if blocks else None)
        issue = node.network.publication_error if node.network else None
        if issue and issue["code"] == "model_forbidden":
            state["model_policy_group"] = issue.get("details",{}).get("path")
        if issue and issue["code"] == "placement_forbidden":
            state["placement_policy_group"] = issue.get("details",{}).get("path")
        goal_view = {"mode": "system", "status": control["project"]["status"]}
        policy = node.state.node_policy()
        goal_id = node.state.goal_material
        readable = node.state.readable_materials() if state["materials_readable"] else {}
        completion = node.config.project.get("completion", {})
        if goal_id in readable:
            schema = readable[goal_id]
            if materials.shown_in_workbench(schema):
                cached = node.state.cached_access("state.get", {"material": goal_id, "id": "project_goal"})
                acl = node.state._guard(node.operator(), cached)
                phase = node.state.project_goal_snapshot(acl=acl, project_status=goal_view["status"])["phase"]
            else:
                phase = None
            if phase:
                goal_view = {"mode": "phased", "material": goal_id, "status": phase["status"], "roles": list(phase["roles"])}
                if completion.get("goal") == goal_id:
                    goal_view["finishers"] = completion["writer_roles"]
                    goal_view["managers"] = {}
                    for role_id in phase["roles"]:
                        grant = node.config.characters[role_id]["permissions"].get("write", {}).get(goal_id, {})
                        if "set_status" in grant.get("actions", ()):
                            destinations = [t["to"] for t in grant.get("transitions", schema["status_transitions"])
                                            if phase["status"] in t["from"] and t["to"] != "complete"
                                            and t["to"] in grant.get("statuses", schema["status_values"])]
                            if destinations:
                                goal_view["managers"][role_id] = destinations
                    if phase["status"] == "complete":
                        record = node.store.get_record(goal_id, "project_goal") or {}
                        note = record.get("status_note", {})
                        goal_view["confirmed_by"] = note.get("author", {}).get("role_id") or "operator"
                        goal_view["evidence"] = [
                            {**ref, "name": readable[ref["material"]].get("name") or ref["material"]}
                            for ref in note.get("evidence_refs", [])
                            if ref["material"] in readable and readable[ref["material"]].get("show_in_web", True)
                        ]
                writable = policy is None or policy["materials"].get(goal_id, {}).get("write")
                if (phase["initialized"] and state["ready"] and writable and control["project"]["status"] != "completed"
                        and (request.headers.get("authorization") or request.headers.get("x-workbench-session"))):
                    goal_view["revision"] = phase["revision"]
                    goal_view["next"] = [t["to"] for t in schema["status_transitions"] if phase["status"] in t["from"]]
                    goal_view["requirements"] = schema.get("status_requirements", {})
        if goal_view["mode"] == "system" and not completion.get("goal"):
            material = completion.get("material")
            if material in readable and materials.shown_in_workbench(readable[material]):
                goal_view["completion_material"] = {"material": material, "name": readable[material].get("name") or material}
        folder = node.shared_folder
        if request.headers.get("authorization") or request.headers.get("x-workbench-session"):
            folder_summary = folder.status()
        elif (folder.enabled and folder.readable()
              and node.config.states["shared_files"].get("show_in_web", True)):
            folder_summary = {"enabled":True, "readonly":True}
        else:
            folder_summary = None
        files_authenticated = bool(request.headers.get("authorization") or request.headers.get("x-workbench-session"))
        files_local = file_browser_local(request)
        file_materials = [
            {"material":folder.material, "name":folder.schema["name"], "kind":folder.schema["kind"],
             "scope":folder.schema["scope"], "folder":folder.schema.get("folder"),
             "local":files_local and files_authenticated, "download":files_authenticated,
             "write":files_authenticated and (policy is None or bool(policy["materials"].get(folder.material, {}).get("write")))}
            for folder in node.file_folders()
            if folder.readable() and folder.schema.get("show_in_web", True)
            and (not folder.private_files or files_authenticated and files_local)
        ]
        display_profile = profile_details
        if labels := profile_details.get("material_labels"):
            visible = {key for key, spec in readable.items() if materials.shown_in_workbench(spec)}
            visible.update(folder["material"] for folder in file_materials)
            display_profile = {**profile_details, "material_labels": {key: name for key, name in labels.items() if key in visible}}
        return {
            "project_id":node.config.project_id, "project_name":node.config.project.get("name") or node.config.project_id,
            "output_language":node.config.output_language,
            "project_folder":{"path":str(spaces.root),"local":local_view},
            "standalone_idle":node.standalone_idle,
            "shared_folder":folder_summary,
            "host_shared_folders": shared_workspace.summary(
                node.config, include_paths=files_authenticated
            ),
            "file_materials":file_materials,
            "goal_phase":goal_view,
            "spaces":({**spaces.catalog(),"view":spaces.key_for(node)} if spaces.catalog() else None),
            "node_id":node.config.node_id, "version":node.config.version, "project_status":control["project"]["status"],
            "roles":{k:v.get("name") or k for k,v in node.config.characters.items()}, "agent_profile":display_profile,
            **({"runtime_defaults":runtime_details} if request.headers.get("authorization") or request.headers.get("x-workbench-session") else {}),
            "member_profiles":profiles, "node_names":names, "member_names_version":member_directory.version, "execution_source":node.config.deployment.get("execution_source"),
            "member_presence":node.network.presence(selected) if node.network else {node.config.node_id:"online"},
            "state":state,
            "network":{"can_issue_join_tokens":node.network.can_publish_common,
                       "token_materials": {key: {"name": spec.get("name") or key, "scope": spec["scope"], "proposal": bool(spec.get("proposal"))}
                                           for key, spec in node.config.states.items()} if node.network.can_publish_common else {},
                       "can_publish_common":node.network.can_publish_common} if node.network else None,
            "runtime":{"project_completed":node.state.ready and await asyncio.to_thread(node.state.project_complete),
                       "budget":{k:control["budget"].get(k) for k in ("reserved_tokens","used_tokens")}},
        }

    @app.get("/api/workbench/readiness")
    async def workbench_readiness(request: Request):
        operator(request)
        issues = []
        from ..executor_catalog import inventory
        installed = await asyncio.to_thread(inventory) if node.config.deployment["execution_source"]!="host" else {}
        registered = {h["model"] for h in node.store.active_host_models()} if node.config.deployment["execution_source"]=="host" else None
        for group_id, group in node.config.groups.items():
            if not group_enabled(group):
                continue
            first = node.config.resolve(group_id)
            flow = node.config.flows.get(first.get("flow_id"), {})
            for step in flow.get("steps", [None]):
                try:
                    resolved = node.config.resolve(group_id,step) if step else first
                    node.runtime.require_runtime_binding(resolved)
                    if registered is not None and resolved["model"] not in registered:
                        raise ResearchError("host_binding","尚无已登记宿主承接该型号",{"model":resolved["model"]})
                    if registered is None:
                        executor=node.config.raw["executors"].get(resolved.get("executor"),{})
                        kind=executor.get("kind")
                        machine=installed.get(kind,{})
                        if kind in installed and (not machine["adapter"] or not machine["installed"] and not executor.get("command")):
                            raise ResearchError("executor_unavailable","执行节点缺少执行端或框架适配器",
                                                {"executor":kind,"binding":resolved.get("executor")})
                except ResearchError as exc:
                    issues.append({"group":group_id,"step":step and step["id"], **exc.to_dict()})
        for error in (node.config_error, node.driver_error, node._reconcile_error):
            if error:
                issues.append(error)
        from .instances import current_driver_blocks
        issues.extend(current_driver_blocks(node.store))
        return {"issues":issues}

    @app.get("/api/workbench/model-usage")
    async def workbench_model_usage(request: Request, deepseek_currency: str = Query("CNY",pattern="^(CNY|USD)$")):
        workbench_reader(request)
        from cordate.pricing import read_usage_report
        return await asyncio.to_thread(read_usage_report, node.store.path, deepseek_currency)

    @app.get("/api/workbench/storage")
    async def disk_storage(request: Request, path: str = Query("",max_length=4096)):
        operator(request)
        from .storage import inspect_folder
        return await asyncio.to_thread(inspect_folder,spaces.root,path)

    @app.get("/api/workbench/storage/database")
    async def disk_database(request: Request):
        operator(request)
        from .storage import database_counts
        return await asyncio.to_thread(database_counts,node.store.path)

    @app.post("/api/shared-folder/{action}")
    async def shared_folder_action(action: str, request: Request):
        operator(request)
        folder = node.shared_folder
        if action == "enable":
            if node.network and not node.network.can_publish_common and not folder.enabled:
                raise ResearchError("forbidden", "请在共同配置发布节点启用共享文件夹")
            return await folder.enable()
        if not folder.enabled:
            raise ResearchError("folder_disabled", "请先启用共享文件夹")
        node.state._guard(node.operator()).specs("read", "shared_files")
        if action == "sync":
            return await folder.sync()
        check_local_view(request)
        if action == "resolve":
            data = await body(request)
            return await folder.resolve(data.get("id"), data.get("choice"))
        if action == "mirror":
            return await folder.mirror((await body(request)).get("path"))
        if action == "open" and folder.enabled:
            from ..native_folders import open_folder
            if not folder.root.exists():
                await folder.sync()
            return await asyncio.to_thread(open_folder, folder.root)
        raise ResearchError("invalid_action", "未知的共享目录操作")

    @app.get("/api/file-materials/{material}")
    async def file_material_entries(material: str, request: Request, cursor: str | None = Query(None,max_length=4096)):
        folder, principal = file_material(request, material)
        args = {"material":material, "limit":100, "sort":[{"field":"domain.path","direction":"asc"}]}
        if cursor:
            args["cursor"] = cursor
        result = await node.state.call("state.query", args, principal)
        if principal.admin and file_browser_local(request):
            result["conflicts"] = [
                {"id":item["id"], "path":item["path"], "change":item["change"]}
                for item in folder.meta("conflicts", [])
            ]
        return result

    @app.get("/api/file-materials/{material}/download/{record_id}")
    async def file_material_download(material: str, record_id: str, request: Request):
        operator(request)
        _, principal = file_material(request, material)
        record = (await node.state.call("state.get", {"material":material, "id":record_id}, principal))["record"]
        path, _ = await folder_io(node.state.resolve_content, material, record_id, principal)
        return FileResponse(path, media_type="application/octet-stream", filename=record["domain"]["path"].rsplit("/",1)[-1])

    async def append_file_entry(request, folder, principal, path, content_ref=None):
        entry = {"record_type":"item", "domain":{"path":path}}
        if content_ref is not None:
            entry.update(record_type="file", content_ref=content_ref)
        receipt = await node.state.call("state.append", {"material":folder.material,"entry":entry}, principal,
                                        operation_id=request.headers.get("x-operation-id") or new_id("file"))
        if receipt["status"] == "rejected":
            error = receipt.get("error") or {}
            raise ResearchError(error.get("code","file_rejected"), error.get("message","无法保存文件材料"))
        if receipt["status"] != "committed":
            return {"pending":True}
        try:
            await folder.sync()
        except (ResearchError, OSError) as exc:
            return {"saved":True, "sync_error":str(exc)}
        return {"saved":True}

    @app.post("/api/file-materials/{material}/upload")
    async def file_material_upload(material: str, request: Request, path: str = Query(max_length=2048)):
        folder, principal = file_material(request, material, write=True)
        path = relative_path(path)
        await folder.sync()
        with tempfile.TemporaryFile() as stream:
            async for chunk in request.stream():
                await folder_io(stream.write, chunk)
            stream.seek(0)
            content_ref = await folder_io(node.state.import_content_stream, stream, "application/octet-stream", principal)
        return await append_file_entry(request, folder, principal, path, content_ref)

    @app.post("/api/file-materials/{material}/mkdir")
    async def file_material_mkdir(material: str, request: Request):
        folder, principal = file_material(request, material, write=True)
        path = relative_path((await body(request)).get("path"))
        await folder.sync()
        return await append_file_entry(request, folder, principal, path)

    @app.post("/api/file-materials/{material}/open")
    async def file_material_open(material: str, request: Request):
        operator(request)
        check_local_view(request)
        folder, _ = file_material(request, material)
        await folder.sync()
        from ..native_folders import open_folder
        return await folder_io(open_folder, folder.root)

    @app.post("/api/file-materials/{material}/sync")
    async def file_material_sync(material: str, request: Request):
        operator(request)
        folder, _ = file_material(request, material)
        status = await folder.sync()
        return {"last_sync":status["last_sync"], "conflicts":len(status["conflicts"])}

    @app.post("/api/file-materials/{material}/resolve")
    async def file_material_resolve(material: str, request: Request):
        operator(request)
        check_local_view(request)
        data = await body(request)
        folder, _ = file_material(request, material, write=data.get("choice")=="local")
        status = await folder.resolve(data.get("id"), data.get("choice"))
        return {"conflicts":len(status["conflicts"])}

    @app.get("/api/workbench/overview")
    async def workbench_overview(request: Request, confirmed_only: bool=False):
        workbench_reader(request)
        node.state._guard(node.operator(), node.state.cached_access("query", {}))
        summary = await workbench_read(request, materials.overview, node.store, node.state.readable_materials(), confirmed_only)
        node.state._guard(node.operator(), node.state.cached_access("query", {}))
        readable = node.state.readable_materials()
        return {"problem": node.config.problem, "materials": {
            name: result for name, result in summary.items()
            if name in readable and materials.shown_in_workbench(readable[name])
        }}

    def workbench_material_scope(material):
        acl = node.state._guard(node.operator(), node.state.cached_access("query", {"material": material}))
        acl.specs("read", material)
        schema = acl.definition(material)
        if not materials.shown_in_workbench(schema):
            raise ResearchError("not_found_or_not_visible", "这份材料未在网页中展示")
        return schema

    @app.get("/api/workbench/record-handoffs")
    async def workbench_record_handoffs(request: Request, material: str = Query(max_length=128),
                                        id: str = Query(max_length=300)):
        workbench_reader(request)
        workbench_material_scope(material)
        from ..state.triggers import source_key

        with node.store.lock:
            acl = node.state._guard(node.operator(), node.state.cached_access("query", {"material": material}))
            record = node.store.get_record(material, id, acl.owner(material))
            if record is None:
                return {"items":[]}
            acl.read(material, record)
            control = node.state._control()
            items = []
            for key, rule in node.config.triggers.items():
                if rule["material"] != material:
                    continue
                event_id = control["trigger_sources"].get(source_key(key, material, id))
                event = control["trigger_events"].get(event_id)
                if not event:
                    continue
                outcomes = {}
                for vote in event.get("results", {}).values():
                    value = vote["status"]
                    outcomes[value] = outcomes.get(value, 0) + 1
                items.append({"roles":dict(event["roles"]), "closed":len(event["closed"]), "outcomes":outcomes,
                              "independent":key in node.config.task_result_rules})
            return {"items":items}

    @app.get("/api/workbench/material-status")
    async def workbench_material_status(request: Request, material: str, status: str | None = Query(None, max_length=300),
                                        q: str = Query("", max_length=200), before: str = Query("", max_length=80),
                                        before_id: str = Query("", max_length=300), proposals: bool = False,
                                        version: str = Query("", max_length=64)):
        workbench_reader(request)
        schema = workbench_material_scope(material)
        if not schema.get("status_values"):
            raise ResearchError("not_found_or_not_visible", "A shared material with configured statuses is required")
        if proposals and not schema.get("proposal"):
            raise ResearchError("invalid_query", "该材料未启用提案")
        page = await workbench_read(request, materials.status_page, node.store, material, schema,
                                       status=status, q=q, before=before, before_id=before_id,
                                       proposals=proposals, version=version)
        workbench_material_scope(material)
        return page

    @app.api_route("/api/workbench/graph", methods=["GET", "POST"])
    async def workbench_graph(request: Request, material: str, after: str = Query("",max_length=300),
                              q: str = Query("",max_length=200), focus: str = Query("",max_length=300)):
        workbench_reader(request)
        try:
            payload = await request.body()
            cursor = json.loads(payload) if payload else None
        except (ValueError, UnicodeError):
            raise ResearchError("invalid_cursor", "Neighbor cursor must be a JSON array")
        if cursor is not None and (not isinstance(cursor, list) or len(cursor) != 3
                or not all(isinstance(value, str) for value in cursor[:2])
                or type(cursor[2]) is not int or cursor[2] not in (0, 1)):
            raise ResearchError("invalid_cursor", "Neighbor cursor must contain two strings and a direction flag")
        schema = workbench_material_scope(material)
        if schema.get("kind") != "graph":
            raise ResearchError("not_found_or_not_visible", "A shared graph is required")
        if cursor is not None and not focus:
            raise ResearchError("invalid_cursor", "A neighbor cursor requires a focus node")
        page = await workbench_read(request, materials.graph_page, node.store, material, schema,
                                       after=after, query=q, focus=focus, cursor=cursor)
        workbench_material_scope(material)
        return page

    @app.post("/api/view/state/{action}")
    async def local_state(action: str, request: Request):
        check_local_view(request)
        if action not in {"describe", "query", "get"}:
            raise ResearchError("forbidden", "Viewing only supports reading shared materials")
        readable = {name: {} for name, spec in node.config.states.items()
                    if spec.get("scope", "shared") == "shared"}
        viewer = Principal(
            node.config.project_id, node.config.node_id, "", kind="user",
            subject_id="local-viewer", permission_layers=({"read": readable},),
        )
        return await node.state.call("state." + action, await body(request), viewer)

    @app.get("/api/status")
    async def status(request: Request):
        operator(request)
        return await node.status()

    @app.get("/api/network/pending")
    async def pending_network_operations(request: Request):
        operator(request)
        return {"items":node.store.pending_network_operations(node.state.readable_materials())}

    @app.get("/api/workbench/instances")
    async def instance_directory(request: Request, scope: Literal["current", "closed", "standing"]="current",
                                 q: str=Query("", max_length=200), before: str | None=Query(None,max_length=128),
                                 before_id: str | None=Query(None,max_length=256), selected: str | None=Query(None,max_length=256),
                                 before_rank: int | None=Query(None,ge=0,le=2)):
        has_credentials = bool(request.headers.get("authorization") or request.headers.get("x-workbench-session"))
        if scope == "standing":
            workbench_reader(request)
        else:
            operator(request)
        from .instances import instance_page
        return instance_page(node, scope, q, before, before_id, selected, operator=has_credentials, before_rank=before_rank)

    @app.get("/api/workbench/instance-overview")
    async def workbench_instance_overview(request: Request):
        workbench_reader(request)
        has_credentials = bool(request.headers.get("authorization") or request.headers.get("x-workbench-session"))
        from .instances import instance_overview
        return await workbench_read(request, instance_overview, node, operator=has_credentials)

    @app.get("/api/instances")
    async def instances(request: Request, include_history: bool = True):
        operator(request)
        return {"items": node.runtime.list_instances(include_history=include_history)}

    @app.get("/api/instances/{instance_id}/conversations")
    async def conversations(instance_id: str, request: Request, limit: int=Query(30,ge=1,le=100),
                            before: str | None=Query(None,max_length=128), before_id: str | None=Query(None,max_length=256),
                            selected: str | None=Query(None,max_length=256), live: bool=False,
                            live_cursor: str | None=Query(None,max_length=128), live_paged: bool=False):
        operator(request)
        if (before is None) != (before_id is None):
            raise ResearchError("invalid_cursor", "Conversation cursor needs both time and id")
        with node.store.lock:
            row = node.store.db.execute("SELECT json_extract(value,'$.current_execution') FROM local WHERE namespace='instances' AND key=?", (instance_id,)).fetchone()
            if row is None:
                raise ResearchError("not_found", "Instance does not exist")
            eid = row[0]
            record = None
            if eid:
                row = node.store.db.execute("""SELECT key AS execution_id,json_extract(value,'$.owner') AS owner,
                                     json_extract(value,'$.status') AS status FROM local WHERE namespace='executions' AND key=?""", (eid,)).fetchone()
                record = dict(row) if row else None
        active_conversation = node.runtime.history.conversation_for(eid)
        return {
            **node.runtime.history.session_page(instance_id, limit, (before,before_id) if before is not None else None, selected),
            "history_version": node.store.view_id,
            "execution": eid,
            "active_conversation": active_conversation,
            **({"live_output":None if active_conversation else node.runtime.history.live.page(
                instance_id,eid,live_cursor,paged=live_paged)} if live else {}),
            "immediate": await node.immediate_target(record),
        }

    @app.get("/api/instances/{instance_id}/conversations/{conversation}")
    async def history(instance_id: str, conversation: str, request: Request,
                      before: int | None = Query(None, ge=1, le=2**63-1),
                      since: int | None = Query(None, ge=0, le=2**63-1),
                      limit: int = Query(30, ge=1, le=100),
                      fragments: str | None = Query(None, max_length=2400)):
        operator(request)

        def read_history():
            with node.store.read_snapshot() as view, cancellable_sql(view.db):
                if not view.db.execute("SELECT 1 FROM local WHERE namespace='instances' AND key=?",
                                       (instance_id,)).fetchone():
                    raise ResearchError("not_found", "Instance does not exist")
                if before is not None and since is not None:
                    raise ResearchError("invalid_cursor", "Choose one pagination direction")
                known = None
                if fragments is not None:
                    try:
                        cursors = json.loads(fragments)
                        if not isinstance(cursors, list) or len(cursors) > 32 or not all(
                            isinstance(row, list) and len(row) == 3
                            and all(type(n) is int and 0 < n < 2**63 for n in row)
                            for row in cursors
                        ):
                            raise ValueError
                        known = {message: (revision, count) for message, revision, count in cursors}
                    except (ValueError, RecursionError):
                        raise ResearchError("invalid_cursor", "Invalid conversation fragment cursor") from None
                reader = copy(node.runtime.history)
                reader.store = view
                return reader.page(instance_id, conversation, before, limit, since, fragments=known)

        return await workbench_read(request, read_history)

    @app.post("/api/instances")
    async def spawn(request: Request):
        operator(request)
        data = await body(request)
        result = await node.runtime.spawn(data.get("group_id"))
        await node.events.emit("instance_opened", {"result": result})
        return result

    @app.post("/api/instances/{instance_id}/stop")
    async def stop(instance_id: str, request: Request):
        operator(request)
        data = await body(request)
        mode = data.get("mode", "immediate")
        if mode not in {"immediate", "after_current_task"}:
            raise ResearchError("invalid_mode", "Invalid stop mode")
        result = await node.runtime.stop_instance(instance_id, mode)
        await node.events.emit(
            "stop_requested", {"instance_id": instance_id, "mode": mode}
        )
        return result or {"status": "requested"}

    @app.post("/api/instances/{instance_id}/restart")
    async def restart(instance_id: str, request: Request):
        operator(request)
        return await node.runtime.restart(instance_id)

    @app.post("/api/messages")
    async def messages(request: Request):
        operator(request)
        data = await body(request)
        return await node.send_message(
            data.get("instance_id"),
            data.get("content"),
            data.get("mode", "next_round"),
            data.get("allow_defer") is True,
            data.get("expected_execution"),
            operation_id=request.headers.get("x-operation-id"),
        )

    @app.get("/api/config")
    async def configuration(request: Request, section: str = ""):
        operator(request)
        listing = {
            "version": node.config.version,
            "common_version": node.config.common_version,
            "access": {
                "node": node.config.node_id, "master": node.config.project.get("master_node_id"),
                "networked": node.network is not None,
                "can_publish_common": bool(node.network and node.network.can_publish_common),
            },
            "host_efforts": [
                {"model": host["model"], "levels": host["capabilities"].get("reasoning_efforts"),
                 "supported": bool(host["capabilities"].get("reasoning_effort"))}
                for host in node.store.active_host_models()
            ] if node.config.deployment["execution_source"] == "host" else [],
            "topic_inputs": [p for p in LEGACY_PROBLEM_PATHS if p in node.config._files],
            "files": node.config_files() if section in ("", "files") else
                     [{"path":p} for p in node.config._files if p.startswith(("flows/","states/","prompts/"))
                      and (not p.startswith("prompts/") or section in ("instructions","flows"))],
        }
        if section:
            listing["settings"] = {
                "root":node.config.source_document("agents.yaml"),
                "roles":{k:{"model_policy":v.get("model_policy"),
                            **{f:v[f] for f in ("name","execution","executor","model","reasoning_effort","prompt") if f in v}}
                         for k,v in node.config.characters.items()},
                "flows":node.config.flows if section=="instructions" else {
                    key:{"name":flow.get("name"),"steps":[{"id":s["id"],"name":s.get("name"),"model":s.get("model")} for s in flow["steps"]]}
                    for key,flow in node.config.flows.items()
                } if section=="groups" else {},
                "role_paths":{Path(p).stem:p for p in node.config._files if p.startswith("characters/") and p.endswith((".yaml",".yml"))} if section=="groups" else {},
                "flow_names":{k: f.get("name") or k for k,f in node.config.flows.items()},
            }
        if section == "flows":
            listing["settings"]["prompt_uses"] = Counter(
                item["prompt"] for item in (*node.config.characters.values(), *node.config.groups.values(),
                    *(step for flow in node.config.flows.values() for step in flow["steps"]))
                if item.get("prompt")
            )
        if section == "roles":
            listing["settings"]["proposal_materials"] = [k for k,s in node.config.states.items() if s.get("proposal")]
            listing["settings"]["materials"] = {
                key: state.get("name") or key for key, state in node.config.states.items()
            }
        return listing

    @app.get("/api/config/file")
    async def configuration_file(request: Request, path: str):
        operator(request)
        return {
            "path": path,
            "content": node.read_config_file(path),
            "version": node.config.version,
        }

    def role_permissions():
        config = node.config
        return {
            "version": config.version,
            "roles": {key: material_switches(role["permissions"], config.states)
                      for key, role in config.characters.items()},
            "network": node.network is not None,
            "editable": not node.network or node.network.can_publish_common,
        }

    @app.get("/api/view/permissions")
    async def local_permissions(request: Request):
        check_local_view(request)
        return role_permissions()

    @app.get("/api/config/permissions")
    async def permissions(request: Request):
        operator(request)
        return role_permissions()

    @app.post("/api/config/roles")
    async def create_role(request: Request):
        operator(request)
        data = await body(request)
        config = node.config
        if node.network and not node.network.can_publish_common:
            raise ResearchError("forbidden", "新角色须由共同配置发布节点发布")
        if data.get("expected_version") != config.version:
            raise ResearchError("version_conflict", "智能体配置已更新，请重新打开创建角色")
        key, name, prompt = (data.get(k) for k in ("id", "name", "instructions"))
        if key is not None and name is not None and key != name:
            raise ResearchError("invalid_role", "角色只需一个名称，名称与引用必须一致")
        key = name if name is not None else key
        if not isinstance(key, str) or not SCHEME_NAME.fullmatch(key):
            raise ResearchError("invalid_role", "角色标识须以英文字母或数字开头，只可包含英文字母、数字、下划线、点和短横线，最多 128 个字符")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ResearchError("invalid_role", "请填写角色名称和工作说明")
        role_path, prompt_path = f"characters/{key}.yaml", f"prompts/{key}.md"
        occupied = {p.casefold() for p in config._files}
        if occupied.intersection(p.casefold() for p in (role_path, f"characters/{key}.yml", prompt_path)):
            raise ResearchError("role_exists", "此角色标识或同名提示词已存在")
        grants = data.get("materials", {})
        if not isinstance(grants, dict):
            raise ResearchError("invalid_role", "材料权限格式无效")
        read, write, propose = {}, {}, {}
        for material, bits in grants.items():
            if (material not in config.states or not isinstance(bits, dict) or
                    set(bits) - {"read", "append", "propose"} or any(type(flag) is not bool for flag in bits.values())):
                raise ResearchError("invalid_role", "材料或权限无效")
            if bits.get("read"):
                read[material] = {}
            if bits.get("propose"):
                if not config.states[material].get("proposal"):
                    raise ResearchError("invalid_role", "该材料未启用提案")
                propose[material] = {}
            if bits.get("append"):
                write[material] = {"actions": ["append"]}
        permissions = {side: values for side, values in (("read", read), ("write", write), ("propose", propose)) if values}
        role = {"required_assets": ["project.yaml"], "permissions": permissions}
        save = node.publish_config if node.network else node.edit_config
        receipt = await save({role_path: yaml_bytes(role).decode(), prompt_path: prompt}, config.version)
        return {**receipt, "role_id": key}

    @app.post("/api/config/permissions/{role_id}")
    async def save_permissions(role_id: str, request: Request):
        operator(request)
        data = await body(request)
        config = node.config
        if data.get("expected_version") != config.version:
            raise ResearchError("version_conflict", "配置已更新，请重新加载权限")
        if role_id not in config.characters:
            raise ResearchError("not_found", "Unknown character")
        path = next(f for f in (f"characters/{role_id}.yaml", f"characters/{role_id}.yml")
                    if f in config._files)
        document = config.source_document(path)
        changes = data.get("materials")
        set_material_switches(document, changes, config.states)
        current = material_switches(config.characters[role_id]["permissions"], config.states)
        if all(bool(changes.get(m, {}).get(k)) == enabled
               for m, row in current.items() for k, enabled in row.items()):
            return {"status": "unchanged", "version": config.version}
        files = {path: yaml.safe_dump(document, allow_unicode=True, sort_keys=False)}
        save = node.publish_config if node.network else node.edit_config
        return await save(files, config.version)

    @app.post("/api/config")
    async def edit_configuration(request: Request):
        operator(request)
        data = await body(request)
        if not isinstance(data.get("files"), dict):
            raise ResearchError("invalid_edit", "files must be an object")
        return await node.edit_config(data["files"], data.get("expected_version", ""), from_runtime_settings=True)

    @app.get("/api/config/publications")
    async def publication_submissions(request: Request, before: int | None = Query(None,gt=0,le=2**63-1),
                                      limit: int = Query(12,ge=1,le=50)):
        operator(request)
        if node.network is None or not node.network.can_publish_common:
            raise ResearchError("forbidden","请在原发布节点查看提交记录")
        return node.store.publication_submissions(before,limit)

    @app.get("/api/config/publications/{operation_id}/files")
    async def publication_files(operation_id: str, request: Request):
        operator(request)
        if node.network is None or not re.fullmatch(r"publication:[0-9a-f]{64}",operation_id):
            raise ResearchError("invalid_operation","需要完整的共同配置发布操作编号")
        return await node.network.submitted_config_files(operation_id)

    @app.get("/api/config/publications/{operation_id}")
    async def publication_receipt(operation_id: str, request: Request):
        operator(request)
        match = re.fullmatch(r"publication:([0-9a-f]{64})",operation_id)
        if not match:
            raise ResearchError("invalid_operation","需要完整的共同配置发布操作编号")
        return node.store.publication_receipt(match[1])

    @app.post("/api/config/publish")
    async def publish_configuration(request: Request):
        operator(request)
        data = await body(request)
        if not isinstance(data.get("files"), dict):
            raise ResearchError("invalid_edit", "files must be an object")
        return await node.publish_config(
            data["files"], data.get("expected_version", "")
        )

    @app.post("/api/project/control")
    async def project_control(request: Request):
        operator(request)
        data = await body(request)
        statuses = {"pause": "paused", "resume": "running", "stop": "stopped"}
        if data.get("action") not in statuses:
            raise ResearchError("invalid_action", "Choose pause, resume or stop")
        if data.get("action")=="resume":
            from ..network_card import require
            await asyncio.to_thread(require,node.root,config=node.config)
            await node.sync_file_folders()
            if not spaces.catalog():
                from .spaces import require_run_bindings
                require_run_bindings(node)
        receipt=await node.state.submit_control_change(
            {"kind": "project_status", "status": statuses[data["action"]]},
            operation_id=request.headers.get("x-operation-id")
            or new_id("operator_control"),
        )
        if data["action"]=="resume" and receipt.get("status")=="committed":
            node.standalone_idle=False
            if node.dispatch_scope()[0]:
                wake_bound_host(node)
        return receipt

    @app.post("/api/executions/{execution_id}/recover")
    async def recover_backend(execution_id: str, request: Request):
        operator(request)
        if node.driver is None:
            raise ResearchError(
                "host_recovery_required",
                "The original host controller must recover its execution",
            )
        return await node.driver.recover_execution(execution_id)

    def check_token_config(data):
        if "expected_config_version" in data and data["expected_config_version"] != node.network.config.version:
            raise ResearchError("version_conflict", "角色配置已更新，请重新核对材料权限后提交")

    @app.post("/api/network/token-policy/preview")
    async def preview_token_roles(request: Request):
        operator(request)
        if node.network is None or not node.network.can_publish_common:
            raise ResearchError("publisher_required", "请在课题的原发布节点预览 Token 授权")
        from cordate.network.token_policy import policy_for_roles
        data = await body(request)
        if set(data) != {"roles"}:
            raise ResearchError("invalid_token_policy", "请选择允许执行的角色")
        config = node.network.config
        return {"version": config.version, "policy": policy_for_roles(data["roles"], config)}

    @app.post("/api/network/node-token")
    @app.post("/api/network/join-token")
    async def create_join_token(request: Request):
        operator(request)
        if node.network is None:
            raise ResearchError("not_networked", "This is a single-node project")
        from cordate.network.join_token import DEFAULT_MAX_NODES, issue
        data = await body(request)
        scoped_route = request.url.path.endswith("/node-token")
        if scoped_route != ("policy" in data):
            raise ResearchError("invalid_token_policy", "请使用与授权类型一致的签发入口")
        if set(data) - {"policy", "max_nodes", "trusted_replica", "expected_config_version"} or ("policy" in data and not isinstance(data["policy"], dict)):
            raise ResearchError("invalid_token_policy", "请输入有效的 token 权限")
        check_token_config(data)
        return issue(node.network, data.get("max_nodes", DEFAULT_MAX_NODES), policy=data.get("policy"),
                     trusted_replica=data.get("trusted_replica", False))

    @app.get("/api/network/tokens")
    async def issued_node_tokens(request: Request, after: str = Query("",max_length=64), limit: int = Query(30,ge=1,le=60)):
        operator(request)
        if node.network is None:
            raise ResearchError("not_networked","本地项目没有节点 token")
        from cordate.network.join_token import issued_tokens
        return issued_tokens(node.network,after,limit)

    @app.get("/api/network/tokens/{token_id}/code")
    async def read_issued_code(token_id: str, request: Request):
        operator(request)
        if node.network is None:
            raise ResearchError("not_networked", "本地项目没有节点 Token")
        from cordate.network.join_token import issued_code
        return issued_code(node.network,token_id)

    @app.post("/api/network/tokens/{token_id}/policy")
    async def edit_node_token_policy(token_id: str, request: Request):
        operator(request)
        if node.network is None:
            raise ResearchError("not_networked","本地项目没有节点 token")
        from cordate.network.join_token import update_token_policy
        data = await body(request)
        if not {"policy","expected_revision"} <= set(data) or set(data) - {"policy","expected_revision","expected_config_version"}:
            raise ResearchError("invalid_token_policy","请提交此 token 的权限及版本")
        check_token_config(data)
        return update_token_policy(node.network,token_id,data["policy"],data["expected_revision"])

    @app.post("/api/network/invite")
    async def invite(request: Request):
        operator(request)
        if node.network is None:
            raise ResearchError("not_networked", "This is a single-node project")
        data = await body(request)
        return node.network.join_info(
            node_id=data.get("node_id"),
            endpoint_public=data.get("endpoint_public"),
            include_publication=True,
        )

    @app.post("/api/network/leave")
    async def leave(request: Request):
        operator(request)
        if node.network is None:
            raise ResearchError("not_networked", "This is a single-node project")
        return await node.network.leave()

    @app.post("/api/state/{action}")
    async def state(action: str, request: Request):
        operator(request)
        data = await body(request)
        if action not in {
            "describe",
            "get",
            "query",
            "append",
            "update",
            "board",
            "set_status",
            "replace",
            "invalidate",
            "export",
        }:
            raise ResearchError("unknown_tool", "Unknown state action")
        op = request.headers.get("x-operation-id") or new_id("operator")
        return await node.state.call(
            "state." + action, data, node.operator(), operation_id=op
        )

    @app.post("/api/content")
    async def upload_content(request: Request):
        operator(request)
        mime_type = request.headers.get("content-type", "application/octet-stream")
        if len(mime_type) > 200 or any(ord(c) < 32 for c in mime_type):
            raise ResearchError("invalid_content", "Invalid content type")
        content_ref = node.state.import_content(
            await request.body(), mime_type, node.operator()
        )
        return {"content_ref": content_ref, "shared": False}

    @app.get("/api/content/{material}/{record_id}")
    async def download_content(material: str, record_id: str, request: Request):
        operator(request)
        path, mime_type = node.state.resolve_content(
            material, record_id, node.operator()
        )
        mime_type = str(mime_type).split(";", 1)[0].strip()
        if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime_type):
            mime_type = "application/octet-stream"
        return FileResponse(path, media_type=mime_type, filename=record_id)

    @app.get("/api/exports/{sha256}")
    async def download_export(sha256: str, request: Request):
        operator(request)
        path = await node.state.resolve_export_async(sha256, node.operator())
        return FileResponse(
            path,
            media_type="application/json",
            filename="research-state-" + sha256[:12] + ".json",
        )

    @app.get("/api/events")
    async def events(request: Request, after: int = 0):
        operator(request)
        return node.events.since(max(0, after))

    @app.get("/api/events/stream")
    async def stream(request: Request, after: int = 0):
        operator(request)

        async def generate():
            cursor = max(0, after)
            while not await request.is_disconnected():
                result = await node.events.wait(cursor, 15)
                cursor = result["cursor"]
                yield "event: update\ndata: " + canonical_json(result) + "\n\n"

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.post("/api/hosts")
    async def register_host(request: Request):
        operator(request)
        data = await body(request)
        return node.auth.issue_host(
            data.get("name", ""), data.get("model", ""), data.get("capabilities", {})
        )

    @app.post("/api/hosts/{host_id}/capabilities")
    async def update_host_capabilities(host_id: str, request: Request):
        operator(request)
        data = await body(request)
        return node.auth.update_host_capabilities(host_id, data.get("capabilities"))

    @app.delete("/api/hosts/{host_id}")
    async def revoke_host(host_id: str, request: Request):
        operator(request)
        node.auth.revoke_host(host_id)
        for instance in node.runtime.list_instances(include_history=False):
            execution_id = instance.get("current_execution")
            if (
                execution_id
                and node.runtime.get_execution(execution_id)["owner"] == host_id
            ):
                await node.runtime.stop_instance(instance["instance_id"], "immediate")
        return {"status": "revoked"}

    @app.post("/api/hosts/{host_id}/rotate")
    async def rotate_host(host_id: str, request: Request):
        operator(request)
        return node.auth.rotate_host(host_id)

    @app.get("/api/host/instances")
    async def host_instances(request: Request, include_history: bool = True, ready_only: bool = False,
                             dispatch_candidates: bool = False):
        identity = host(request)
        if (ready_only or dispatch_candidates) and (
            not node.state.ready or (await node.state.control_snapshot("project"))["project"]["status"] != "running"
        ):
            return {"items":[]}
        if dispatch_candidates:
            enabled, matches_workspace = node.dispatch_scope()
            if not enabled:
                return {"items": []}
            return {"items": node.store.host_dispatch_candidates(identity["host_id"], matches_workspace=matches_workspace)}
        return {"items": node.runtime.list_instances(include_history=include_history)}

    @app.post("/api/host/prepare")
    async def prepare(request: Request):
        host(request)
        data = await body(request)
        identity = host(request)
        # The operator registered a fixed controller/model before this request.
        # Model-controlled request fields cannot supply or change admission.
        capabilities = {
            **identity["capabilities"],
            "model_admission": identity.get("model_admission"),
        }
        spec = await node.runtime.prepare_execution(
            data.get("instance_id"),
            owner=identity["host_id"],
            capabilities=capabilities,
        )
        token = node.auth.issue_host_execution(_bearer(request), spec["execution_id"])
        return {"spec": spec, "execution_token": token, "mcp_url": node.mcp_endpoint, "supports_output": True}

    @app.post("/api/host/executions/{execution_id}/report")
    async def report(execution_id: str, request: Request):
        host(request)
        data = await body(request)
        identity = host(request)
        result = await node.runtime.report_execution(
            execution_id, data, owner=identity["host_id"]
        )
        if result.get("duplicate") or result.get("ignored"):
            return result
        if data.get("kind") == "output":
            await node.events.emit("execution_output", {
                "type": "output", "execution_id": execution_id,
                "instance_id": result["instance_id"],
                "text": data["text"], "item": data["item"], "delta": data.get("delta") is True,
            })
        else:
            await node.events.emit("execution_report", {
                "execution_id": execution_id, "kind": data.get("kind"),
                "output": data.get("output") if isinstance(data.get("output"), str) else None,
            })
        return result

    @app.get("/api/host/executions/{execution_id}")
    async def recover_execution(execution_id: str, request: Request, status_only: bool = False):
        identity = host(request)
        record = node.runtime.get_execution(execution_id, header=status_only)
        if record["owner"] != identity["host_id"]:
            raise ResearchError(
                "permission_denied", "Execution belongs to another host"
            )
        if status_only:
            return {"execution_id":execution_id, "status":record["status"], "model":record["spec"]["model"]}
        token = None
        if record["status"] not in {"finished", "rejected", "settling"}:
            node.runtime.check_execution_admission(
                execution_id,
                {
                    **identity["capabilities"],
                    "model_admission": identity.get("model_admission"),
                },
            )
            token = node.auth.issue_host_execution(_bearer(request), execution_id)
        return {
            "spec": record["spec"],
            "status": record["status"],
            "report_seq": record["report_seq"],
            "supports_output": True,
            "usage": record.get("usage"),
            "handle": record.get("handle"),
            "execution_token": token,
            "mcp_url": node.mcp_endpoint,
        }

    @app.get("/api/host/executions/{execution_id}/messages")
    async def host_messages(execution_id: str, request: Request):
        identity = host(request)
        return {"items": await node.host_messages(execution_id, identity["host_id"])}

    @app.get("/api/host/executions/{execution_id}/checkpoint")
    async def host_checkpoint(execution_id: str, request: Request):
        identity = host(request)
        await node.runtime.checkpoint(execution_id, owner=identity["host_id"])
        return {"allowed": True, "execution_id": execution_id}

    @app.post("/api/host/executions/{execution_id}/messages/{message_id}/ack")
    async def acknowledge_message(execution_id: str, message_id: str, request: Request):
        host(request)
        data = await body(request) if await request.body() else {}
        identity = host(request)
        return await node.acknowledge_host_message(
            execution_id, identity["host_id"], message_id,
            delivery=data.get("delivery", "delivered"),
        )

    @app.get("/api/execution/tools")
    async def execution_tools(request: Request):
        identity = execution(request)
        return {
            "tools": node.runtime.execution_toolset(
                identity["execution_id"]
            ).descriptors
        }

    @app.post("/api/execution/tools/{tool_id}")
    async def invoke(tool_id: str, request: Request):
        execution(request)
        data = await body(request)
        request_id = request.headers.get("x-tool-call-id")
        if not request_id or len(request_id) > 256:
            raise ResearchError(
                "call_id_required",
                "A stable X-Tool-Call-Id from the trusted bridge is required",
            )
        identity = execution(request)
        call_id = identity["execution_id"] + ":http:" + request_id
        return await node.invoke_execution_tool(
            identity["execution_id"], tool_id, data, call_id
        )

    @app.api_route("/mcp", methods=["GET", "DELETE"])
    async def mcp_no_stream(request: Request):
        execution(request)
        if request.method == "DELETE":
            sid = request.headers.get("mcp-session-id")
            record = node.store.get_local("mcp_sessions", sid) if sid else None
            if record and record.get("token_hash") == token_hash(_bearer(request)):
                node.store.delete_local("mcp_sessions", sid)
                return Response(status_code=204)
        return Response(status_code=405, headers={"Allow": "POST"})

    @app.post("/mcp")
    async def mcp(request: Request):
        execution(request)
        payload = await body(request)
        request_id = payload.get("id")
        method, params = payload.get("method"), payload.get("params", {})
        if (
            payload.get("jsonrpc") != "2.0"
            or not isinstance(method, str)
            or not isinstance(params, dict)
            or isinstance(request_id, (dict, list, bool))
        ):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid JSON-RPC request"},
                },
                status_code=400,
            )
        headers = {}
        if method == "initialize":
            sid = secrets.token_urlsafe(32)
            version = params.get("protocolVersion")
            version = version if version in PROTOCOLS else PROTOCOLS[0]
            # Finishing an execution or revoking its credential can occur while
            # the request body arrives. Authenticate within the session write.
            with node.store.transaction():
                identity = execution(request)
                node.store.put_local(
                    "mcp_sessions",
                    sid,
                    {
                        "execution_id": identity["execution_id"],
                        "token_hash": token_hash(_bearer(request)),
                        "protocol": version,
                        "initialized": False,
                    },
                )
            headers["Mcp-Session-Id"] = sid
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "cordate", "title": "Cordate", "version": "0.17.0"},
                "instructions": "These tools are bound to one research execution. They cannot change your role, owner, budget or lifecycle.",
            }
        else:
            sid = request.headers.get("mcp-session-id", "")
            initializing = method == "notifications/initialized"
            with node.store.transaction() if initializing else nullcontext():
                identity = execution(request)
                session = node.store.get_local("mcp_sessions", sid)
                if (
                    not session
                    or session.get("execution_id") != identity["execution_id"]
                    or session.get("token_hash") != token_hash(_bearer(request))
                ):
                    return JSONResponse(
                        {
                            "error": {
                                "code": "session_not_found",
                                "message": "Initialize this execution-scoped MCP connection first",
                            }
                        },
                        status_code=404,
                    )
                if (
                    request.headers.get("mcp-protocol-version", session["protocol"])
                    != session["protocol"]
                ):
                    return JSONResponse(
                        {
                            "error": {
                                "code": "protocol_mismatch",
                                "message": "MCP protocol version mismatch",
                            }
                        },
                        status_code=400,
                    )
                if initializing:
                    if not session["initialized"]:
                        node.store.put_local(
                            "mcp_sessions", sid, {**session, "initialized": True}
                        )
                    return Response(status_code=202)
            if "id" not in payload:
                # A cancellation notification does not prove a tool had no effect.
                return Response(status_code=202)
            if method == "ping":
                result = {}
            elif not session["initialized"]:
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32002,
                            "message": "Initialization is incomplete",
                        },
                    }
                )
            elif method in {"tools/list", "tools/call"}:
                descriptors = node.runtime.execution_toolset(
                    identity["execution_id"]
                ).descriptors
                mapped = {}
                for item in descriptors:
                    logical = item.get("id") or item.get("name")
                    if not logical:
                        continue
                    mapped[logical.replace(".", "__", 1)] = (logical, item)
                if method == "tools/list":
                    result = {
                        "tools": [
                            {
                                "name": name,
                                "description": item.get("description", ""),
                                "inputSchema": item.get("input_schema")
                                or item.get("inputSchema")
                                or item.get("parameters", {}),
                            }
                            for name, (_, item) in sorted(mapped.items())
                        ]
                    }
                else:
                    chosen = mapped.get(params.get("name"))
                    if not chosen or not isinstance(params.get("arguments", {}), dict):
                        return JSONResponse(
                            {
                                "jsonrpc": "2.0",
                                "id": request_id,
                                "error": {
                                    "code": -32602,
                                    "message": "Unknown tool or invalid arguments",
                                },
                            }
                        )
                    try:
                        value = await node.invoke_execution_tool(
                            identity["execution_id"],
                            chosen[0],
                            params.get("arguments", {}),
                            f"{identity['execution_id']}:mcp:{sid}:{canonical_json(request_id)}",
                        )
                    except ResearchError as exc:
                        value = {"status": "failed", "error": exc.to_dict()}
                    result = {
                        "content": [{"type": "text", "text": canonical_json(value)}],
                        "structuredContent": value,
                        "isError": value.get("status") in {"failed", "unknown"},
                    }
            else:
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": "Method not found"},
                    }
                )
        return JSONResponse(
            {"jsonrpc": "2.0", "id": request_id, "result": result}, headers=headers
        )

    if local_view:
        from .developer import register_developer
        register_developer(app, port=port, check_local=check_local_view, node=node)

    if primary_app:
        child_apps={}
        async def route_space(scope,receive,send):
            key=scope["path_params"]["space_key"]
            if not spaces.catalog() or key not in spaces.catalog()["profiles"] or key==spaces.catalog()["primary"]:
                await JSONResponse({"error":{"message":"未知智能体配置"}},status_code=404)(scope,receive,send)
                return
            child=await spaces.get(key)
            if key not in child_apps:
                child_apps[key]=create_app(child,manage_lifecycle=False,allowed_origins=allowed_origins,
                                           local_view=local_view,spaces=spaces)
            await child_apps[key](scope,receive,send)
        app.mount("/s/{space_key}",route_space)
    return app
