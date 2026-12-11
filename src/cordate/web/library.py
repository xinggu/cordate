"""Reusable scheme library, served independently of a research project."""
import asyncio
import json
import time
from fastapi import Request
from fastapi.responses import FileResponse, Response
from pathlib import Path

from ..config import agent_profiles
from ..errors import ResearchError


async def content(request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4_194_304:
            raise ResearchError("too_large", "智能体配置请求超过 4 MiB")
        data.extend(chunk)
    return bytes(data)


async def body(request):
    try:
        value = json.loads(await content(request))
    except (ValueError, UnicodeError):
        raise ResearchError("invalid_json", "请提交有效的 JSON 对象")
    if not isinstance(value, dict):
        raise ResearchError("invalid_json", "请提交有效的 JSON 对象")
    return value


def register_library(app, library_scope, library_owner, *, node=None):
    from ..executor_catalog import KINDS, discover, inventory
    from ..util import await_owned, digest
    import httpx
    cache = {}
    pending = {}
    pi_generation = 0
    pi_setup = None

    from ..config import workbench

    def local_settings(request):
        if library_scope(request) is not None:
            raise ResearchError("forbidden", "请从本机工作台管理发现路径和默认节点资料")

    @app.get("/api/workbench/settings")
    async def get_settings(request: Request):
        local_settings(request)
        settings = await asyncio.to_thread(workbench.preferences)
        report = await asyncio.to_thread(agent_profiles.directory_report, settings)
        from .onboarding import project_directory_report
        projects=await asyncio.to_thread(project_directory_report,settings)
        return {**settings,"directories":report["directories"],"project_directories":projects}

    @app.post("/api/workbench/settings")
    async def save_settings(request: Request):
        local_settings(request)
        return await asyncio.to_thread(workbench.save, await body(request))

    @app.get("/api/workbench/directories")
    async def directories(request: Request):
        local_settings(request)
        return await asyncio.to_thread(agent_profiles.directory_report)

    @app.post("/api/workbench/directories")
    async def change_directory(request: Request):
        local_settings(request)
        data = await body(request)
        if data.get("action")=="scan":
            return await asyncio.to_thread(workbench.scan_directories)
        await asyncio.to_thread(workbench.change_directory, data.get("action"), data.get("path"))
        return await asyncio.to_thread(agent_profiles.directory_report)

    @app.get("/api/workbench/project-directories")
    async def project_directories(request: Request):
        local_settings(request)
        from .onboarding import project_directory_report
        return await asyncio.to_thread(project_directory_report)

    @app.post("/api/workbench/network-card")
    async def network_card(request: Request):
        from ..network_card import require, require_open
        from ..spaces import load_spaces,location,profile_path
        from .onboarding import resolve_folder
        data=await body(request)
        if data.get("target")=="current" and node is not None:
            remote=library_scope(request) is not None
            root=node.root
            if "space" in data:
                project,_=location(root)
                catalog=load_spaces(project)
                if not catalog or data["space"] not in catalog["profiles"]:
                    raise ResearchError("not_found","课题中没有该智能体配置")
                root=profile_path(project,data["space"])

        else:
            local_settings(request)
            remote=False
            root=await asyncio.to_thread(resolve_folder,data["key"]) if "key" in data else None
        check=require_open if data.get("key") else require
        profile=await asyncio.to_thread(check,root,data.get("node_profile"),use_defaults=not remote and data.get("use_defaults") is True)
        return {"ready":True,"profile":profile}

    @app.post("/api/workbench/folders/pick")
    async def pick_folder(request: Request):
        local_settings(request)
        from ..native_folders import choose_folder
        return await asyncio.to_thread(choose_folder)

    @app.post("/api/workbench/folders/open")
    async def open_folder(request: Request):
        local_settings(request)
        from ..native_folders import open_folder
        from ..spaces import location
        from .onboarding import resolve_folder
        data=await body(request)
        target=data.get("target")
        if target=="current" and node is not None:
            path=location(node.root)[0]
        elif target=="project":
            path=await asyncio.to_thread(resolve_folder,data.get("key"))
        elif target=="agent_profile":
            from ..config.sources import is_user_template, template_directory
            key = data.get("key")
            if not is_user_template(key):
                raise ResearchError("invalid_folder", "请选择已保存的智能体配置")
            def open_profile():
                from ..config.sources import profile_layout_lock
                with profile_layout_lock():
                    profiles = agent_profiles.organize_profile_folders()
                    if not any(profile["id"] == key for profile in profiles):
                        raise ResearchError("not_found", "配置库中找不到该智能体配置")
                    return open_folder(template_directory(key))
            return await asyncio.to_thread(open_profile)
        elif target in {"schemes","projects"}:
            path=data.get("path")
            prefs=await asyncio.to_thread(workbench.preferences)
            if path not in prefs.get("paths" if target=="schemes" else "project_paths",[]):
                raise ResearchError("forbidden","请选择已登记的目录")
        else:
            raise ResearchError("invalid_folder","请选择已知的工作台目录")
        return await asyncio.to_thread(open_folder,path)

    @app.post("/api/workbench/executors/pi/setup")
    async def setup_pi(request: Request):
        nonlocal pi_setup
        if library_scope(request) is not None:
            raise ResearchError("forbidden", "请从执行节点的本机工作台检查或安装 Pi")
        try:
            from cordate_executors.pi import ensure_runtime
        except ImportError as exc:
            raise ResearchError("executor_unavailable", "请先安装框架的 executors 包") from exc

        async def check():
            nonlocal pi_generation
            await asyncio.to_thread(ensure_runtime, verify=True)
            pi_generation += 1

        if pi_setup is None or pi_setup.done():
            pi_setup = asyncio.create_task(check())
        await await_owned(pi_setup)
        return {"installed":True}

    @app.post("/api/workbench/environment")
    async def executor_environment(request: Request):
        local_settings(request)
        from ..execution_setup import configure
        data=await body(request)
        kind=data.get("executor")
        bindings={k:v for k,v in node.config.raw.get("executors",{}).items() if v["kind"]==kind} if node else {}
        selected=data.get("binding") or (node.config.deployment.get("defaults",{}).get("executor") if node else None)
        if selected not in bindings:
            if data.get("binding"):
                raise ResearchError("unknown_executor","此项目没有所选执行端绑定")
            if len(bindings)>1:
                raise ResearchError("ambiguous_executor","请选择项目执行端绑定",{"bindings":list(bindings)})
            selected=next(iter(bindings),None)
        return await configure(kind,data.get("action","check"),data.get("provider","openai"),data.get("model",""),
                               binding=bindings.get(selected),root=node.root if node else None)

    @app.get("/api/workbench/executors")
    async def local_executors(request: Request):
        scope = library_scope(request)
        result = await asyncio.to_thread(inventory)
        result["pi"]["can_setup"] = scope is None and result["pi"]["adapter"]
        result["host"] = {"installed":node is not None and node.store.any_active_auth_host(), "adapter":True}
        return {"executors":result}

    @app.get("/api/workbench/executors/{kind}/models")
    async def local_models(kind: str, request: Request, binding: str = "", refresh: bool = False):
        library_scope(request)
        if kind not in (*KINDS, "host"):
            raise ResearchError("unknown_executor", "未知执行端")
        spec = {}
        if binding:
            spec = node.config.raw.get("executors", {}).get(binding) if node else None
            if not spec or spec.get("kind") != kind:
                raise ResearchError("unknown_executor", "此节点没有该执行端配置")
        registered = node.store.active_host_models() if kind == "host" and node is not None else []
        key = (kind, binding)
        generation = pi_generation if kind == "pi" else 0
        signature = digest([spec, registered, generation])
        cached = cache.get(key)
        if not refresh and cached and cached[0]==signature and time.monotonic()<cached[1]:
            return cached[2]

        async def probe():
            try:
                result = await asyncio.wait_for(discover(kind, spec, node.root if node else Path.home(), registered), 20)
            except (OSError, TimeoutError, ValueError, KeyError, TypeError, ImportError, ResearchError, httpx.HTTPError):
                result = {"models":[], "source":"", "message":"暂时无法读取此执行端的模型目录，可刷新或手动填写。"}
            if kind != "pi" or generation == pi_generation:
                cache[key] = signature, time.monotonic() + (180 if result["models"] else 20), result
            return result

        flight = (key, signature)
        if flight not in pending:
            task = asyncio.create_task(probe())
            pending[flight] = task
            task.add_done_callback(lambda completed: pending.pop(flight, None))
        return await asyncio.shield(pending[flight])

    @app.get("/library/")
    async def library_page():
        return FileResponse(Path(__file__).with_name("static") / "library.html", media_type="text/html")

    @app.get("/api/agent-profiles")
    async def profile_catalog(request: Request):
        scope = library_scope(request)
        catalog = await asyncio.to_thread(agent_profiles.catalog, scope)
        return {**catalog, "can_open_folders":scope is None}

    from ..config import flow_library

    @app.get("/api/agent-profiles/flows")
    async def list_flows(request: Request):
        return {"items": await asyncio.to_thread(flow_library.catalog, library_scope(request))}

    @app.post("/api/agent-profiles/flows")
    async def save_flow(request: Request):
        scope = library_scope(request)
        return await asyncio.to_thread(flow_library.save, await body(request), scope, library_owner())

    @app.post("/api/agent-profiles/flows/{key}/copy")
    async def copy_flow(key: str, request: Request):
        scope = library_scope(request)
        return await asyncio.to_thread(flow_library.copy_to_draft, key, await body(request), scope)

    @app.get("/api/agent-profiles/role-starters")
    async def role_starters(request: Request):
        library_scope(request)
        from ..config.prompt_library import starters
        return {"items": await asyncio.to_thread(starters)}

    @app.get("/api/agent-profiles/runtime-defaults")
    async def scheme_runtime_defaults(request: Request, base: str):
        return await asyncio.to_thread(agent_profiles.profile_runtime_defaults, base, library_scope(request))

    @app.get("/api/agent-profiles/prompt-preview")
    async def prompt_preview(request: Request, base: str, version: str, role: str | None = None,
                             flow: str | None = None, step: str | None = None, variant: str | None = None):
        return await asyncio.to_thread(agent_profiles.prompt_previews, base, version, library_scope(request),
                                       role=role, flow=flow, step=step, variant=variant)

    @app.get("/api/agent-profiles/source")
    async def profile_source(request: Request, base: str):
        return await asyncio.to_thread(agent_profiles.source_view, base, library_scope(request))

    @app.post("/api/agent-profiles/yaml-draft")
    async def profile_yaml_draft(request: Request):
        scope = library_scope(request)
        return await asyncio.to_thread(agent_profiles.yaml_draft, await body(request), scope)

    @app.post("/api/agent-profiles")
    async def save_agent_profile(request: Request):
        scope = library_scope(request)
        return await asyncio.to_thread(agent_profiles.save_editor, await body(request), scope, library_owner())

    @app.post("/api/agent-profiles/{key}/revisions")
    async def revise_agent_profile(key: str, request: Request):
        scope = library_scope(request)
        return await asyncio.to_thread(agent_profiles.save_editor, await body(request), scope, library_owner(), base=key)

    @app.delete("/api/agent-profiles/{key}")
    async def delete_agent_profile(key: str, request: Request):
        scope = library_scope(request)
        data = await body(request)
        return await asyncio.to_thread(agent_profiles.delete, key, data.get("updated_at"), scope)

    @app.get("/api/agent-profiles/{key}/archive")
    async def profile_archive(key: str, request: Request):
        archive = await asyncio.to_thread(agent_profiles.archive, key, library_scope(request))
        return Response(archive, media_type="application/zip",
                        headers={"Content-Disposition":f'attachment; filename="agent-{key[5:]}.zip"'})

    @app.post("/api/agent-profiles/import")
    async def import_agent_profile(request: Request, request_id: str, name: str):
        library_scope(request)
        return await asyncio.to_thread(agent_profiles.import_archive, request_id, name, await content(request), library_owner())

    @app.post("/api/agent-profiles/{key}/projects")
    async def create_profile_project(key: str, request: Request):
        scope = library_scope(request)
        return await asyncio.to_thread(agent_profiles.create_task, key, await body(request), scope)
