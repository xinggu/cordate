"""Local operator's task-oriented MCP. Loading it never launches a research worker."""

import asyncio
import os
import subprocess
import sys
import threading
import webbrowser
from functools import wraps
from typing import Literal

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .config import agent_profiles, workbench
from .config.runtime_defaults import PLUGIN_MODELS
from .errors import ResearchError


async def home_url():
    port = int(os.environ.get("CORDATE_WORKBENCH_PORT", "8764"))
    if not 1 <= port <= 65535:
        raise ResearchError("invalid_port", "工作台端口无效")
    url = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(trust_env=False, timeout=2) as client:

        async def ready():
            try:
                response = await client.get(url + "/api/workbench/projects")
            except httpx.ConnectError:
                return False
            if response.status_code != 200 or not isinstance(response.json().get("items"), list):
                raise ResearchError("port_busy", "该端口已由其他服务占用")
            return True

        if not await ready():
            child = subprocess.Popen(
                [sys.executable, "-m", "cordate", "workbench", "--port", str(port)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            threading.Thread(target=child.wait, daemon=True).start()
            for _ in range(60):
                await asyncio.sleep(0.15)
                if await ready():
                    break
            else:
                raise ResearchError("workbench_unavailable", "未能启动本机工作台，请检查安装和端口")
    return url


def operator_result(operation):
    @wraps(operation)
    async def wrapped(*args, **kwargs):
        try:
            return await operation(*args, **kwargs)
        except ResearchError as exc:
            return {
                "status": "needs_selection" if exc.code.startswith("ambiguous") else "blocked",
                "error": exc.to_dict(),
            }

    return wrapped


def create_server(plugin_client=None):
    if plugin_client is not None and plugin_client not in PLUGIN_MODELS:
        raise ValueError("Unknown Cordate plugin client")
    server = FastMCP("Cordate 科研工作台")
    pending = {}

    def creation_settings(runtime):
        client = plugin_client
        if client is None:
            # Older launchers and manually registered MCP servers have no manifest marker.
            try:
                params = server.get_context().session.client_params
            except ValueError:
                params = None
            caller = params.clientInfo.name.lower() if params else ""
            client = next((key for key in PLUGIN_MODELS if key in caller), None)
        if client not in PLUGIN_MODELS:
            return None
        changes = dict(runtime or {})
        model = changes.get("model", PLUGIN_MODELS[client])
        if not isinstance(model, str) or not model.strip() or model.strip() == "YOUR_MODEL_ID":
            raise ResearchError("invalid_runtime", "请选择明确的模型标识")
        return {"client": client, "runtime": {**changes, "model": model.strip()}}

    def remember(**record):
        import secrets

        token = secrets.token_urlsafe(24)
        pending[token] = {"lock": asyncio.Lock(), **record}
        asyncio.get_running_loop().call_later(1800, pending.pop, token, None)
        return token

    async def resumable(operation, values=None, defaults=False, token=None):
        try:
            return await operation(values or {}, defaults)
        except ResearchError as exc:
            if exc.code != "node_profile_required":
                raise
            if token is None:
                token = remember(operation=operation, values={})
            pending[token]["values"].update(values or {})
            return {
                "status": "needs_profile",
                "error": exc.to_dict(),
                "continuation": token,
                "next": {"tool": "manage_project", "action": "continue", "continuation": token},
                "instruction": "只询问 missing 或 invalid 中的资料。用 continue、原 continuation 和补充的 node_profile 继续；取消用 cancel。",
            }

    @server.tool()
    @operator_result
    async def open_workbench(
        project: str = "",
        target: Literal["workbench", "folder"] = "workbench",
        node_profile: dict | None = None,
        use_defaults: bool = False,
    ) -> dict:
        """打开本机科研工作台。可按名称或本机项目标识直接打开指定课题，仅打开页面。"""
        if target == "folder":
            from .workbench_projects import project_folder

            return await project_folder(project)

        async def open_page(profile, defaults):
            if project:
                from .workbench_projects import open_project

                result = await open_project(project, profile, defaults)
                url = result["url"] + result["open_path"]
            else:
                url = (await home_url()) + "/"
            opened = await asyncio.to_thread(webbrowser.open, url)
            return {**(result if project else {}),"url": url, "browser_opened": opened}

        return await resumable(open_page, node_profile, use_defaults)

    @server.tool()
    @operator_result
    async def configuration_directories(
        action: Literal["list", "scan", "add", "remove", "default"] = "list",
        path: str = "",
        kind: Literal["schemes", "projects"] = "schemes",
    ) -> dict:
        """管理本机目录。kind=projects 发现已有课题、设置默认保存位置；schemes 发现可复用方案。"""
        if kind == "projects":
            from .web.onboarding import project_directory_report

            if action in {"add", "remove", "default"}:
                await asyncio.to_thread(workbench.change_directory, action, path, kind=kind)
            return await asyncio.to_thread(project_directory_report)
        if action == "default":
            raise ResearchError("invalid_settings", "默认保存位置适用于科研项目目录")
        if action in {"add", "remove"}:
            await asyncio.to_thread(workbench.change_directory, action, path)
        report = await asyncio.to_thread(
            workbench.scan_directories if action == "scan" else agent_profiles.directory_report
        )
        catalog = await asyncio.to_thread(agent_profiles.catalog)
        report["builtins"] = [p for p in catalog["templates"] if "path" not in p]
        report["library"] = catalog["profiles"]
        return report

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    @operator_result
    async def project_status(project: str = "", execution_id: str = "") -> dict:
        """查看本机项目状态、活动、最近确认材料和阻塞。指定项目可查看节点、实例、用量或桌面轮次详情。"""
        from .workbench_projects import project_status as status

        return await status(project, execution_id)

    @server.tool()
    @operator_result
    async def manage_project(
        action: Literal["create", "confirm", "runtime", "join", "open", "start", "pause", "resume", "round", "continue", "cancel"],
        project: str = "",
        configuration: str = "",
        problem: str = "",
        invitation: str = "",
        request_id: str = "",
        task: str = "",
        parent: str = "",
        node_profile: dict | None = None,
        use_defaults: bool = False,
        continuation: str = "",
        proposed_problem: str = "",
        runtime: dict | None = None,
        publish_reserved: bool = False,
        save_as: str = "",
    ) -> dict:
        """创建课题先用 create 预览；模型默认按当前插件选择，用户指定时可在 create 传 runtime.model。problem 填用户原题，题意含糊可另传 proposed_problem 草案。向用户展示推荐方案与最终题面，用户确认后才用 confirm 和原 continuation 创建。数学题推荐 Pharos，用户可选其他配置或原题。缺名片用 continue 补齐，取消用 cancel。也支持加入、打开、启停课题和手动单轮。加载时向用户说明 runtime_settings 及网页和会话调整入口。runtime 操作省略 project、指定 configuration 可查方案初始值，修改并另存方案时提供 save_as。指定 project 调整当前课题，可选 configuration 选择已采用的方案。省略 runtime 查看设置，传入所需字段调整，例如 {"executor":"pi","model":"供应商/型号","reasoning_effort":"high","capacities":{"workers":2}}。"""
        from .workbench_projects import manage_project as manage

        if action == "runtime":
            from .workbench_projects import project_runtime, scheme_runtime
            if not project:
                return await asyncio.to_thread(scheme_runtime,configuration,runtime,save_as,request_id)
            return await project_runtime(project, configuration, runtime, publish_reserved)
        if action == "create":
            creation = creation_settings(runtime)
            async def preview(profile, defaults):
                from .network_card import require

                await asyncio.to_thread(require, supplied=profile, use_defaults=defaults, remember=False)
                details = await asyncio.to_thread(agent_profiles.project_preview, problem, configuration, proposed_problem,
                                                  creation=creation)
                token = remember(preview=details, values=dict(profile), parent=parent, request_id=request_id, creation=creation)
                return {"status": "needs_confirmation", **details, "continuation": token,
                        "instruction": "向用户说明选中方案的 runtime_defaults 和两个调整入口，请用户选择方案并确认题面。有扩写时展示完整草案，可改用原题。收到确认后用 confirm 和原 continuation 创建。"}
            return await resumable(preview, node_profile, use_defaults)

        if action in {"confirm", "continue", "cancel"}:
            record = pending.get(continuation)
            if record is None:
                raise ResearchError("continuation_expired", "原操作已取消或已过期，请重新发起")
            async with record["lock"]:
                if "result" in record:
                    return record["result"]
                if action == "cancel":
                    for key in ("preview", "operation", "values"):
                        record.pop(key, None)
                    record["result"] = {"status": "cancelled"}
                    return record["result"]
                if "preview" in record:
                    details = record["preview"]
                    if action != "confirm":
                        return {"status":"needs_confirmation", **details, "continuation":continuation}
                    if runtime is not None and creation_settings(runtime) != record["creation"]:
                        raise ResearchError("preview_changed", "运行设置已改动，请用 create 重新预览")
                    chosen = agent_profiles.configuration_id(details["choices"], configuration or details["configuration"])
                    final_problem = problem or details["problem"]
                    if proposed_problem or final_problem not in (details["problem"], details["original_problem"]):
                        raise ResearchError("preview_changed", "题面已改动，请用 create 重新展示草案并确认")
                    async def create_confirmed(profile, defaults):
                        return await manage("create", configuration=chosen, problem=final_problem,
                                            request_id=record["request_id"], parent=record["parent"] or None,
                                            node_profile=profile, use_defaults=defaults, creation=record["creation"])
                    record["operation"] = create_confirmed
                    record.pop("preview")
                    record["confirmed"] = True
                elif action == "confirm" and not record.get("confirmed"):
                    raise ResearchError("needs_profile", "请使用 continue 提交所需的节点资料")
                result = await resumable(
                    record["operation"],
                    {**record["values"], **(node_profile or {})},
                    use_defaults,
                    continuation,
                )
                if result.get("status") != "needs_profile":
                    record.pop("operation", None)
                    record.pop("values", None)
                    record["result"] = result
                return result

        async def perform(profile, defaults):
            return await manage(
                action,
                project,
                configuration,
                problem,
                invitation,
                request_id,
                task,
                parent or None,
                profile,
                defaults,
            )

        return await resumable(perform, node_profile, use_defaults)

    @server.tool()
    @operator_result
    async def configure_environment(
        executor: Literal["pi", "codex", "claude", "deepseek_harness"] = "pi",
        action: Literal["check", "setup", "login"] = "check",
        project: str = "",
        provider: str = "openai",
        model: str = "",
        binding: str = "",
    ) -> dict:
        """检查或安装执行环境。指定项目时由该执行节点实际检查。Pi 会核验 Goal、账号和模型目录；
        login 可打开 Pi 的交互授权，授权完成后再 check。仅指定 model 时对该型号预检。"""
        if project:
            from .workbench_projects import node_environment

            return await node_environment(project, executor, action, provider, model, binding)
        from .execution_setup import configure

        return await configure(executor, action, provider, model)

    @server.tool()
    @operator_result
    async def update_model_catalog(
        action: Literal["review", "publish", "refresh_local"] = "review",
        revision: str = "",
        entries: list[dict] | None = None,
        executor: Literal["pi", "codex", "claude", "deepseek_harness"] = "pi",
        project: str = "",
    ) -> dict:
        """更新系统 API 价目，或刷新本机执行端的可用模型。review 返回现行条目与官方来源。
        按核价技能检查官方证据后传 revision、entries 发布；refresh_local 仅读取账户目录。"""
        from .catalog_updates import publish_catalog, review_catalog

        if action == "review":
            return await asyncio.to_thread(review_catalog)
        if action == "publish":
            return await asyncio.to_thread(publish_catalog, revision, entries)
        if project:
            from .workbench_projects import refresh_models

            return await refresh_models(project, executor)
        from .executor_catalog import discover
        from pathlib import Path

        return await discover(executor, {}, Path.home())

    return server


def main():
    create_server(os.environ.get("CORDATE_PLUGIN_CLIENT")).run(transport="stdio")


if __name__ == "__main__":
    main()
