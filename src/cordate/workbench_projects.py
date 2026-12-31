"""Project operations for the local workbench operator."""

import asyncio
import json
import os
from pathlib import Path
from urllib.parse import quote

import httpx
import yaml

from .config.agent_profiles import catalog, configuration_id
from .config.runtime_defaults import change_runtime, keep_restricted_models, runtime_summary
from .config import load_project
from .errors import ResearchError
from .spaces import load_spaces, private_directory, profile_path
from .util import digest, new_id
from .web import onboarding, projects


def _projects():
    live = {p["url"]: p for p in projects.running(with_roots=True)}
    rows = []
    for item in onboarding.project_list():
        registered = live.get(item.get("url"), {})
        root = registered.get("root")
        if not root and item.get("local_key"):
            root = item.get("folder_path") or str(onboarding.resolve_folder(item["local_key"]))
        if root:
            key = item.get("folder_key") or onboarding.folder_key(root)
            rows.append({**item, "key": "local:" + key, "root": root})
    return rows


def _select(rows, name, fields):
    matches = [item for item in rows if name and any(item.get(k) == name for k in fields)]
    if len(matches) == 1:
        return matches[0]
    choices = [
        {k: r[k] for k in ("key", "id", "name", "node_name", "path", "folder_path") if k in r}
        for r in matches or rows
    ]
    raise ResearchError(
        "ambiguous_selection" if matches else "not_found", "请用列表中的标识选择", {"choices": choices}
    )


async def project_folder(project):
    from .native_folders import open_folder

    row = _select(await asyncio.to_thread(_projects), project, ("key", "project_id", "name", "folder_path"))
    return await asyncio.to_thread(open_folder, row["root"])


def _loaded_runtime(root, *, active=False):
    if active:
        spaces = load_spaces(root)
        if spaces and spaces["execution"]["space"] != spaces["primary"]:
            root = profile_path(root, spaces["execution"]["space"])
    config = load_project(root)
    return runtime_summary(config.source_document("agents.yaml"))


async def open_project(project, node_profile=None, use_defaults=False):
    row = _select(await asyncio.to_thread(_projects), project, ("key", "project_id", "name"))
    root = Path(row["root"])
    if not row.get("url"):
        from .network_card import require_open

        await asyncio.to_thread(require_open, root, node_profile, use_defaults=use_defaults)
    async with onboarding.opening(root):
        result = await onboarding.launch(root)
    return {**result, "runtime_settings":await asyncio.to_thread(_loaded_runtime, root, active=True),
            "settings_url":result["url"] + "/open?setup=1"}


async def _request(client, url, route, *, payload=None, token=None, params=None, headers=None):
    request_headers = {"Authorization": "Bearer " + token} if token else {}
    if headers:
        request_headers.update(headers)
    options = {"json": payload, "headers": request_headers}
    if params is not None:
        options["params"] = params
    response = await client.request(
        "GET" if payload is None else "POST",
        url + route,
        **options,
    )
    if response.status_code==404 and route=="/api/workbench/network-card":
        raise ResearchError("node_update_required","这个联网节点仍在运行旧版服务。请在当前工作结束后重新打开节点，再启动或继续研究。")
    if response.is_error:
        error = response.json().get("error", {})
        raise ResearchError(
            error.get("code", "node_request"), error.get("message", "节点请求失败"), error.get("details")
        )
    return response.json()


async def _node_context(client, row, *, detail=False, configuration=""):
    url = row["url"]
    route = "/api/workbench/summary" if detail else "/api/workbench/summary?local_only=true"
    summary = await _request(client, url, route)
    if (summary["project_id"], summary["node_id"]) != (row["project_id"], row["node_id"]):
        raise ResearchError("node_changed", "节点身份已变化，请重新查看项目")
    spaces = summary.get("spaces") or {}
    active = spaces.get("execution", {}).get("space")
    if configuration:
        choices = [{"id":key, **profile} for key,profile in spaces.get("profiles", {}).items()]
        active = configuration if configuration in spaces.get("profiles", {}) else _select(
            choices, configuration, ("name", "template"))["id"]
    if active and active != spaces["primary"]:
        url += "/s/" + quote(active, safe="")
        summary = await _request(client, url, route)
    token = (private_directory(Path(row["root"])) / "operator.token").read_text().strip()
    return url, summary, token


def _binding(row, url, spaces):
    path = (
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        / "cordate/desktop-plugin.json"
    )
    if not path.exists():
        return None
    root = Path(row["root"])
    if spaces and spaces.get("view") != spaces.get("primary"):
        root = profile_path(root, spaces["view"])
    data = json.loads(path.read_text())
    if (
        Path(data["private_directory"]).resolve() == private_directory(root).resolve()
        and data["url"].rstrip("/") == url
    ):
        return path
    return None


def _next(issue, url, key):
    code = str(issue.get("code", ""))
    if code == "host_binding":
        return {"url": url + "/#config/node", "message": "登记该模型的宿主，或在运行设置选择已安装的执行端"}
    if any(word in code for word in ("pi_", "auth", "unavailable", "capability", "adapter")):
        detail = issue.get("details") or {}
        return {
            "tool": "configure_environment",
            "project": key,
            "action": "check",
            **{k: detail[k] for k in ("executor", "binding") if isinstance(detail, dict) and detail.get(k)},
            "message": "检查项目所在节点的执行环境",
        }
    return {"url": url + "/#config/groups", "message": "检查课题运行设置"}


async def project_status(project="", execution_id=""):
    rows = await asyncio.to_thread(_projects)
    if project:
        matches = [r for r in rows if project in (r["key"], r["name"], r["project_id"])]
        if not matches or len({r["project_id"] for r in matches}) > 1 or execution_id and len(matches) > 1:
            rows = [_select(rows, project, ("key", "project_id", "name"))]
        else:
            rows = matches
    elif execution_id:
        raise ResearchError("invalid_project", "查询指定轮次时请选择项目")
    semaphore = asyncio.Semaphore(5)
    async with httpx.AsyncClient(timeout=12, trust_env=False) as client:

        async def inspect(row):
            base = {k: row.get(k) for k in ("key", "name", "project_id", "node_id", "node_name")}
            if not row.get("url"):
                return {**base, "state": "节点未启动", "next": {"action": "open", "project": row["key"]}}
            async with semaphore:
                url, s, token = await _node_context(client, row, detail=bool(project))
                spaces = s.get("spaces") or {}
                if execution_id:
                    from .desktop_plugin import round_detail

                    path = _binding(row, url, spaces)
                    if not path:
                        raise ResearchError("host_binding", "该项目未绑定本机桌面宿主")
                    return await round_detail(path, execution_id)
                ready, page = await asyncio.gather(
                    _request(client, url, "/api/workbench/readiness", token=token),
                    _request(client, url, "/api/workbench/instances?scope=current", token=token),
                )
                issues = ready["issues"]
                state = s["project_status"]
                if state == "running":
                    if issues:
                        state = (
                            "等待配置"
                            if all(
                                i.get("code")
                                in {
                                    "model_required",
                                    "executor_required",
                                    "host_binding",
                                    "executor_unavailable",
                                }
                                for i in issues
                            )
                            else "等待处理"
                        )
                    elif (spaces.get("execution") or {}).get("mode") == "idle" or s.get("standalone_idle"):
                        state = "在线，尚未开始"
                    elif not s["state"]["ready"]:
                        state = "等待同步"
                    else:
                        state = "研究已启动"
                state = {"paused": "已暂停", "completed": "已完成", "stopped": "已停止"}.get(state, state)
                if s["state"].get("blocked_reason"):
                    issues = [*issues, {"code": "state_not_ready", "message": s["state"]["blocked_reason"]}]
                recent = []
                if s["state"].get("materials_readable"):
                    overview = await _request(
                        client, url, "/api/workbench/overview?confirmed_only=true", token=token
                    )
                    recent = sorted(
                        (
                            {"material": m, **v}
                            for m, data in overview["materials"].items()
                            for v in data["items"]
                        ),
                        key=lambda v: v.get("created_at") or "",
                        reverse=True,
                    )[:5]
                items = page["items"] if project else page["items"][:5]
                result = {
                    **base,
                    "state": state,
                    "project_status": s["project_status"],
                    "actions": []
                    if state == "已完成"
                    else [
                        {
                            "tool": "manage_project",
                            "action": "resume"
                            if state == "已暂停"
                            else "start"
                            if (spaces.get("execution") or {}).get("mode") == "idle"
                            else "pause",
                            "project": row["key"],
                        }
                    ],
                    "url": url,
                    "configuration": s["agent_profile"].get("name"),
                    "instances": items,
                    "recent_confirmed": recent,
                    "issues": [{**i, "next": _next(i, url, row["key"])} for i in issues],
                    "usage": s["runtime"]["budget"],
                }
                if project:
                    result["members"] = s["member_presence"]
                    result["usage_by_model"] = await _request(
                        client, url, "/api/workbench/model-usage", token=token
                    )
                return result

        async def one(row):
            try:
                return await inspect(row)
            except (httpx.HTTPError, OSError, ValueError, ResearchError) as exc:
                return {"key": row["key"], "name": row["name"], "state": "暂无法核实", "message": str(exc)}

        nodes = await asyncio.gather(*(one(r) for r in rows))
        if execution_id:
            return {"round": nodes[0]}
        grouped = {}
        for row, node in zip(rows, nodes):
            grouped.setdefault(row["project_id"], []).append(node)
        result = []
        for project_id, members in grouped.items():
            states = {n["state"] for n in members}
            combined = {
                "project_id": project_id,
                "name": members[0]["name"],
                "nodes": members,
                "state": members[0]["state"] if len(states) == 1 else "各节点状态不同",
            }
            if len(members) == 1:
                combined.update(
                    {
                        k: v
                        for k, v in members[0].items()
                        if k in ("key", "instances", "recent_confirmed", "issues")
                    }
                )
            result.append(combined)
        return {"projects": result}


async def manage_project(
    action,
    project="",
    configuration="",
    problem="",
    invitation="",
    request_id="",
    task="",
    parent=None,
    node_profile=None,
    use_defaults=False,
    *,
    creation=None,
):
    if action == "create":
        identity = ["workbench-create", configuration, problem]
        if creation:
            identity.append(creation)
        key = request_id or digest(identity)[:32]
        root = onboarding.destination_for("project-" + key, parent)
        from .network_card import require

        await asyncio.to_thread(
            require, root if root.is_dir() else None, node_profile, use_defaults=use_defaults, remember=False
        )
        existing = load_spaces(root)
        matched = None
        if existing:
            primary = existing["profiles"][existing["primary"]]
            if configuration in (primary.get("name"), primary.get("template")):
                matched = primary["template"]
        if matched is None:
            entries = await asyncio.to_thread(catalog)
            rows = entries["templates"] + entries["profiles"]
            matched = configuration_id(rows, configuration)
        result = await onboarding.create_workspace(
            {
                "configuration": matched,
                "problem": problem,
                "request_id": key,
                "parent": parent,
                "node_profile": node_profile,
                "use_defaults": use_defaults,
            }, creation=creation,
        )
        return {
            **result,
            "key": "local:" + onboarding.folder_key(root),
            "configuration": matched,
            "runtime_settings":await asyncio.to_thread(_loaded_runtime, root),
            "directory": str(root),
            "settings_url": result["url"] + "/project/#config/groups",
        }
    if action == "join":
        result = await onboarding.join_workspace(
            {
                "token": invitation,
                "parent": parent,
                "node_profile": node_profile,
                "use_defaults": use_defaults,
            }
        )
        row = next(r for r in await asyncio.to_thread(_projects) if r.get("url") == result["url"])
        return {**result, "key": row["key"], "runtime_settings":await asyncio.to_thread(_loaded_runtime, Path(row["root"]), active=True),
                "settings_url": result["url"] + "/open?setup=1"}
    if action == "open":
        return await open_project(project, node_profile, use_defaults)
    row = _select(await asyncio.to_thread(_projects), project, ("key", "project_id", "name"))
    if action in {"start", "resume", "round"}:
        from .network_card import require

        root = Path(row["root"])
        spaces = load_spaces(root)
        if row.get("url") and spaces and spaces["execution"]["space"] != spaces["primary"]:
            root = profile_path(root, spaces["execution"]["space"])
        await asyncio.to_thread(require, root, node_profile, use_defaults=use_defaults)
    if not row.get("url"):
        if action not in {"start", "resume"}:
            raise ResearchError("node_offline", "项目节点未启动")
        row.update(await open_project(row["key"], node_profile, use_defaults))
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        url, s, token = await _node_context(client, row)
        if action in {"start","resume","round"} and s.get("network"):
            await _request(client,url,"/api/workbench/network-card",token=token,payload={"target":"current"})
        if action == "round":
            from .desktop_plugin import manual_round

            binding = _binding(row, url, s.get("spaces"))
            if not binding:
                raise ResearchError("host_binding", "该项目未绑定本机桌面宿主")
            return await manual_round(binding, task)
        if action == "pause":
            return await _request(
                client, url, "/api/project/control", token=token, payload={"action": "pause"}
            )
        if action not in {"start", "resume"}:
            raise ResearchError("invalid_action", "请选择项目操作")
        try:
            if s["project_status"] == "completed":
                raise ResearchError("project_completed", "项目已完成")
            ready = await _request(client, url, "/api/workbench/readiness", token=token)
            for issue in ready["issues"]:
                if issue.get("code") in {
                    "executor_unavailable",
                    "host_binding",
                    "model_required",
                    "executor_required",
                }:
                    return {"status": "blocked", "error": issue, "next": _next(issue, url, row["key"])}
            if s.get("spaces"):
                await _request(
                    client, url, "/api/spaces/initial-progress", payload={"activate": True}, token=token
                )
            if s["project_status"] in {"stopped", "paused"} or s.get("standalone_idle"):
                receipt = await _request(
                    client, url, "/api/project/control", token=token, payload={"action": "resume"}
                )
                if receipt.get("status") != "committed":
                    return receipt
            return {"status": "started", "project": row["key"], "url": url}
        except ResearchError as exc:
            if exc.code == "node_profile_required":
                raise
            return {
                "status": "blocked",
                "error": exc.to_dict(),
                "next": _next(exc.to_dict(), url, row["key"]),
            }


def scheme_runtime(configuration, changes=None, save_as="", request_id=""):
    from .config import agent_profiles
    entries = catalog()
    key = configuration_id(entries["templates"] + entries["profiles"], configuration)
    if changes:
        if not save_as.strip():
            raise ResearchError("name_required", "请用 save_as 命名这份带运行默认值的方案副本")
        source = agent_profiles.source_view(key)
        raw = source["documents"]["agents.yaml"]
        change_runtime(raw, changes)
        if "executor" in changes and changes["executor"] is None:
            pinned = {doc.get("executor") for path,doc in source["documents"].items() if path.startswith("characters/")}
            raw["executors"] = {key:v for key,v in raw.get("executors", {}).items() if key in pinned}
        profile = agent_profiles.save({"base":key, "base_version":source["version"], "name":save_as,
            "request_id":request_id or digest(["runtime-preset",key,source["version"],save_as,changes])[:32],
            "documents":{"agents.yaml":raw}})
        key = profile["id"]
    return {"configuration":key, "runtime_defaults":agent_profiles.profile_runtime_defaults(key)}


async def project_runtime(project, configuration="", changes=None, publish_reserved=False):
    row = _select(await asyncio.to_thread(_projects), project, ("key","project_id","name"))
    if not row.get("url"):
        raise ResearchError("node_offline", "请先在科研工作台打开该课题，再调整运行设置")
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        url, summary, token = await _node_context(client,row,configuration=configuration)
        route = "/api/config?section=groups"
        read = await _request(client,url,route,token=token)
        raw = read["settings"]["root"]
        page = url + ("/#config/groups" if "/s/" in url else "/project/#config/groups")
        result = {"configuration":raw.get("name"), "settings_url":page, "project":row["key"]}
        if changes:
            old = yaml.safe_dump(raw,allow_unicode=True,sort_keys=False)
            previous = raw["deployment"].get("defaults", {}).get("model")
            reserved = change_runtime(raw, changes, bind_reserved=publish_reserved or previous in (None,"","YOUR_MODEL_ID"))
            model = raw["deployment"].get("defaults", {}).get("model")
            if changes.get("model") and model != previous and raw.get("model_policies"):
                roles, flows = read["settings"]["roles"], read["settings"]["flows"]
                if any("model_policy" not in role for role in roles.values()):
                    root = Path(row["root"])
                    spaces = summary.get("spaces") or {}
                    if spaces.get("view") and spaces["view"] != spaces["primary"]:
                        root = profile_path(root, spaces["view"])
                    config = await asyncio.to_thread(load_project,root)
                    if config.version != read["version"]:
                        raise ResearchError("version_conflict","课题配置已变更，请重新读取运行设置")
                    roles, flows = config.characters, config.flows
                result["retained_groups"] = keep_restricted_models(raw, roles, flows, previous, model)
            updated = yaml.safe_dump(raw,allow_unicode=True,sort_keys=False)
            publish = bool(reserved and read["access"]["networked"])
            if publish and not read["access"]["can_publish_common"]:
                raise ResearchError("forbidden", "首次填写共享模型准入占位需由配置发布节点完成")
            if publish and not publish_reserved:
                return {**result, "status":"needs_policy_confirmation", "policies":reserved,
                        "instruction":"首次绑定将填入上述共享政策的预留模型名额，确认后以相同设置和 publish_reserved=true 重试。"}
            if old != updated:
                saved = await _request(client,url,"/api/config/publish" if publish else "/api/config",token=token,
                                       payload={"expected_version":read["version"],"files":{"agents.yaml":updated}})
                result.update(saved)
                if saved.get("status") == "pending":
                    return result
                read = await _request(client,url,route,token=token)
        return {**result,"version":read["version"], "runtime_settings":runtime_summary(read["settings"]["root"])}


async def node_environment(project, executor, action, provider, model, binding=""):
    row = _select(await asyncio.to_thread(_projects), project, ("key", "project_id", "name"))
    if not row.get("url"):
        row.update(await open_project(row["key"]))
    async with httpx.AsyncClient(timeout=660, trust_env=False) as client:
        url, _, token = await _node_context(client, row)
        return await _request(
            client,
            url,
            "/api/workbench/environment",
            token=token,
            payload={
                "executor": executor,
                "action": action,
                "provider": provider,
                "model": model,
                "binding": binding,
            },
        )


async def refresh_models(project, executor):
    row = _select(await asyncio.to_thread(_projects), project, ("key", "project_id", "name"))
    if not row.get("url"):
        row.update(await open_project(row["key"]))
    async with httpx.AsyncClient(timeout=35, trust_env=False) as client:
        url, _, token = await _node_context(client, row)
        return await _request(
            client, url, f"/api/workbench/executors/{executor}/models?refresh=true", token=token
        )


async def _task_node_row(project):
    rows = await asyncio.to_thread(_projects)
    if project:
        row = _select(rows, project, ("key", "project_id", "name"))
    else:
        running = [item for item in rows if item.get("url")]
        if len(running) == 1:
            row = running[0]
        elif len(rows) == 1:
            row = rows[0]
        elif rows:
            choices = [
                {
                    key: item[key]
                    for key in ("key", "id", "name", "node_name", "path", "folder_path")
                    if key in item
                }
                for item in (running or rows)
            ]
            raise ResearchError(
                "ambiguous_selection", "请用列表中的标识选择", {"choices": choices}
            )
        else:
            row = _select(rows, project, ("key", "project_id", "name"))
    if not row.get("url"):
        raise ResearchError("node_not_running", "项目节点未启动", {"project": row.get("key")})
    return row


async def task_center(
    project="",
    *,
    action="list",
    task_id="",
    status="",
    kind="",
    role="",
    dispatch_mode="",
    eligibility="",
    q="",
    cursor="",
    limit=30,
    requirements=None,
    configuration="",
):
    if action not in {"list", "get", "preview"}:
        raise ResearchError(
            "invalid_arguments",
            "action 仅支持 list、get、preview",
            {"action": action},
        )
    if action == "get" and not task_id:
        raise ResearchError("invalid_arguments", "action=get 必须提供 task_id")
    if action == "preview" and requirements is not None and not isinstance(requirements, dict):
        raise ResearchError("invalid_arguments", "requirements 必须是对象")
    row = await _task_node_row(project)
    async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
        url, _, token = await _node_context(
            client, row, detail=True, configuration=configuration
        )
        if action == "list":
            params = {
                key: value
                for key, value in (
                    ("q", q),
                    ("status", status),
                    ("kind", kind),
                    ("role", role),
                    ("dispatch_mode", dispatch_mode),
                    ("eligibility", eligibility),
                    ("cursor", cursor),
                )
                if value
            }
            if limit is not None:
                params["limit"] = limit
            return await _request(
                client, url, "/api/workbench/tasks", token=token, params=params
            )
        if action == "get":
            return await _request(
                client,
                url,
                "/api/workbench/tasks/" + quote(task_id, safe=""),
                token=token,
            )
        return await _request(
            client,
            url,
            "/api/workbench/tasks/eligibility-preview",
            token=token,
            payload=requirements if requirements is not None else {},
        )


async def dispatch_task(
    project,
    rule,
    fields,
    *,
    request_id="",
    replace_id="",
    expected_revision=None,
    configuration="",
):
    if not isinstance(rule, str) or not rule.strip():
        raise ResearchError("invalid_arguments", "rule 必须是非空字符串")
    if not isinstance(fields, dict):
        raise ResearchError("invalid_arguments", "fields 必须是对象")
    row = await _task_node_row(project)
    payload = {"rule": rule, "fields": fields}
    if replace_id:
        payload["replace_id"] = replace_id
    if expected_revision is not None:
        payload["expected_revision"] = expected_revision
    operation_id = request_id or new_id("coordinator")
    async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
        url, _, token = await _node_context(
            client, row, detail=True, configuration=configuration
        )
        return await _request(
            client,
            url,
            "/api/coordinator/tasks/dispatch",
            token=token,
            payload=payload,
            headers={"X-Operation-ID": operation_id},
        )
