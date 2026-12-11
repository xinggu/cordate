"""Developer-only prompt editing on a directly connected local workbench."""
import asyncio
import base64
import binascii
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile
import time
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from ..config import agent_profiles, prompt_library as prompts
from ..config.sources import atomic_write, profile_library
from ..runtime.prompt_preview import configuration_previews as _previews
from ..errors import ResearchError
from ..spaces import load_spaces
from .library import body
from .local_session import is_owner_browser

UI = Path(__file__).with_name("developer_ui")


def credential_path():
    return profile_library().parent / "developer" / "developer.token"


def provision():
    path = credential_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ResearchError("developer_credential", "开发者凭证目录不能是符号链接")
    if not path.exists():
        try:
            atomic_write(path, (secrets.token_urlsafe(48) + "\n").encode(), replace=False)
        except FileExistsError:
            pass
    _credential()
    return path


def _credential():
    path = credential_path()
    if path.parent.is_symlink() or path.is_symlink():
        raise ResearchError("developer_credential", "开发者凭证目录和文件不能是符号链接")
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)), "rb") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 256
                or (os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise ResearchError("developer_credential", "开发者凭证必须位于本机私有文件中")
        value = f.read(257).strip()
    if len(value) < 32:
        raise ResearchError("developer_credential", "开发者凭证无效")
    return value


def _scheme_config(source):
    # Existing source validation supplies effective role/group/step references.
    files = agent_profiles._source(source, apply_prompt_edits=False)
    with tempfile.TemporaryDirectory() as tmp:
        config = agent_profiles._validate(Path(tmp), files)
    return config


def _layout_sections(text, layout):
    return [{"title": part["title"], "source": part.get("source"), "text": text[part["start"]:part["end"]]}
            for part in layout]


def _wire_tasks(body):
    tasks = []
    for message in body.get("messages", body.get("input", [])):
        role = message.get("role")
        if role not in {"user", "assistant", "tool"}:
            continue
        content = message.get("content", "")
        if isinstance(content, list):
            content = "\n".join(block.get("text", json.dumps(block, ensure_ascii=False)) for block in content)
        tasks.append({"title": {"user": "任务与材料", "assistant": "历史回复", "tool": "工具结果"}[role],
                      "text": content})
    return tasks


def _wire_samples():
    indexes = json.loads((UI / "capture-layouts.json").read_text(encoding="utf-8"))
    rows = []
    for name, index in indexes.items():
        if Path(name).name != name or not name.endswith(".json"):
            continue
        path = UI / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if hashlib.sha256(text.encode()).hexdigest() != index["sha256"]:
            raise ResearchError("invalid_prompt", "实录和来源索引的版本不一致，请重新核对文件")
        body = json.loads(text)
        instruction = body
        for key in index["pointer"]:
            instruction = instruction[key]
        scheme, role = index["scheme"], index["role"]
        action = "新建会话" if index["action"] == "new" else "续接会话"
        label = f"{index['scheme_name']} / {role} · {index['adapter']} · {action}"
        rows.append({"name": name, "label": label, "kind": "实测请求 JSON",
                     "scheme": scheme, "scheme_name": index["scheme_name"], "role": role, "group": index["group"],
                     "sections": _layout_sections(instruction, index["layout"]), "task_inputs": _wire_tasks(body),
                     "uses": [index["setup"], "本地受控模型接口", "实例组 " + index["group"]],
                     "editable": False, "text": text})
    return rows


def _framework_samples():
    sample = next((row for row in _wire_samples() if row["name"] == "pharos-pi-new.json"), None)
    if not sample:
        return {}
    return {p["title"]: p["text"].removeprefix("## " + p["title"] + "\n\n")
            for p in sample["sections"] if p["title"] in prompts.FRAMEWORK}


def _defaults(source):
    if source == "framework":
        samples = _framework_samples()
        return {name: {"name": name, "label": name, "kind": "自动插入", "uses": ["新会话与需要更新该段的续接会话"],
                       "editable": True, "text": prompts.CONTENT, "sample": samples.get(name)} for name in prompts.FRAMEWORK}
    if source == "starters":
        return {row["id"]: {"name": row["id"], "label": row["name"], "kind": row["category"],
                            "uses": ["创建智能体 · 角色模板"], "editable": True, "text": row["body"]}
                for row in prompts.starter_defaults()}
    if source.startswith("scheme/"):
        return prompts.prompt_index(_scheme_config(source.removeprefix("scheme/")))
    raise ResearchError("unknown_template", "找不到指定的提示词来源")


def _documents(source):
    config = _scheme_config(source.removeprefix("scheme/")) if source.startswith("scheme/") else None
    values = prompts.prompt_index(config) if config else _defaults(source)
    edits = prompts.overrides(source)
    rows = [{**row, "text": edits.get(key, row["text"]), "version": prompts.revision(row["text"], edits.get(key)),
             "modified": key in edits, **({"original": row["text"]} if key in edits else {})} for key, row in values.items()]
    if config:
        files = {**config._files, **{key: value.encode() for key, value in edits.items() if key in values}}
        rows.extend(_previews(replace(config, _files=files)))
    return rows


def _projects():
    from .onboarding import project_list
    from ..spaces import location
    items = []
    for project in project_list():
        path = project.get("folder_path")
        key = project.get("folder_key")
        if not path or not key:
            continue
        root, _ = location(Path(path))
        catalog = load_spaces(root) or {}
        for space in catalog.get("profiles") or [""]:
            primary = not space or space == catalog.get("primary")
            suffix = "" if primary else "/s/" + quote(space, safe="")
            items.append({"name": project["name"] + (" / " + space if space else ""), "key": key,
                          "suffix": suffix, "url": project.get("url", "").rstrip("/") + suffix + "/developer/"
                          if project.get("url") else None})
    return items


def register_developer(app, *, port, check_local=None, node=None, launch_ticket=None):
    sessions = {}
    ticket_hash = hashlib.sha256(launch_ticket.encode()).digest() if launch_ticket else None
    ticket_deadline = time.monotonic() + 120

    def local(request, *, login_entry=False):
        if check_local:
            check_local(request, login_entry=login_entry)
        if not login_entry and request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403)
        if request.method == "POST" and (request.headers.get("origin") != "http://" + request.headers["host"]
                                         or request.headers.get("x-cordate-developer") != "edit"):
            raise HTTPException(403, "请从本页登录或提交修改")
        try:
            return hashlib.sha256(_credential()).digest()
        except (OSError, ResearchError):
            raise HTTPException(404) from None

    def session_key(request):
        value = request.headers.get("x-cordate-developer-session", "")
        return hashlib.sha256(value.encode()).digest() if 0 < len(value) <= 128 else None

    def valid_session(key, request, expected):
        session = sessions.get(key)
        return (session is not None and session[0] > time.monotonic() and session[1] == request.headers["host"]
                and secrets.compare_digest(expected, session[2]))

    def authorized(request, expected):
        if valid_session(session_key(request), request, expected):
            return True
        auth = request.headers.get("authorization", "")
        if auth.startswith("Basic ") and len(auth) < 1024:
            try:
                user, _, value = base64.b64decode(auth[6:], validate=True).partition(b":")
                return user == b"developer" and secrets.compare_digest(hashlib.sha256(value).digest(), expected)
            except (ValueError, binascii.Error):
                pass
        return False

    async def developer(request: Request):
        if not authorized(request, local(request)):
            if request.headers.get("x-cordate-developer-session"):
                raise HTTPException(401, "开发者会话已过期")
            raise HTTPException(401, "请使用开发者凭证登录", headers={"WWW-Authenticate": 'Basic realm="Cordate Developer"'})

    guard = [Depends(developer)]

    @app.get("/developer/")
    async def page(request: Request):
        # Only the public login form may be displayed on an external navigation.
        if "text/html" in request.headers.get("accept", ""):
            expected = local(request, login_entry=True)
            if request.headers.get("sec-fetch-site") == "cross-site" or not authorized(request, expected):
                return FileResponse(UI / "login.html", headers={"Cache-Control": "no-store"})
        await developer(request)
        response = FileResponse(UI / "index.html", headers={"Cache-Control": "no-store"})
        key = session_key(request)
        if key is not None:
            # Module and stylesheet requests cannot set a custom header. A one-way
            # derivative permits just these static assets, never the catalog/page/API.
            response.set_cookie("cordate_dev_assets", key.hex(), path=request.url.path,
                                max_age=8 * 3600, httponly=True, samesite="strict")
        return response

    @app.get("/developer/login.js")
    async def login_script(request: Request):
        local(request)
        return FileResponse(UI / "login.js", media_type="text/javascript")

    @app.get("/developer/login.css")
    async def login_style(request: Request):
        local(request)
        return FileResponse(UI / "login.css", media_type="text/css")

    @app.post("/developer/session")
    async def login(request: Request):
        nonlocal ticket_hash
        expected = local(request)
        data = await body(request)
        now = time.monotonic()
        if set(data) == {"local"} and data["local"] is True:
            if request.headers.get("sec-fetch-site") != "same-origin":
                raise HTTPException(403, "请从开发者页登录")
            peer = request.client
            if not peer or not await asyncio.to_thread(is_owner_browser, peer.host, peer.port, port):
                raise HTTPException(401, "无法验证当前浏览器的本机身份，可重试或使用开发者凭证。")
            # Bind the issued session to the credential that still exists after verification.
            expected = local(request)
        elif "ticket" in data:
            ticket = data["ticket"]
            if (not isinstance(ticket, str) or len(ticket) > 128 or not ticket_hash or now >= ticket_deadline
                    or not secrets.compare_digest(hashlib.sha256(ticket.encode()).digest(), ticket_hash)):
                raise HTTPException(401, "快捷登录已过期或已使用。")
            ticket_hash = None
        else:
            value = data.get("credential")
            if (not isinstance(value, str) or len(value) > 256
                    or not secrets.compare_digest(hashlib.sha256(value.strip().encode()).digest(), expected)):
                raise HTTPException(401, "凭证内容不匹配，请选择 developer.token 或重新粘贴文件内容。")
        for key in [key for key, session in sessions.items() if session[0] <= now]:
            del sessions[key]
        sid = secrets.token_urlsafe(32)
        sessions[hashlib.sha256(sid.encode()).digest()] = (now + 8 * 3600, request.headers["host"], expected)
        return JSONResponse({"session": sid}, headers={"Cache-Control": "no-store"})

    @app.post("/developer/logout", dependencies=guard)
    async def logout(request: Request):
        sessions.pop(session_key(request), None)
        response = JSONResponse({"closed": True})
        response.delete_cookie("cordate_dev_assets", path=request.url.path.rsplit("/", 1)[0] + "/", samesite="strict")
        return response

    async def asset(request: Request):
        expected = local(request)
        cookie = request.cookies.get("cordate_dev_assets", "")
        if len(cookie) == 64:
            try:
                if valid_session(bytes.fromhex(cookie), request, expected):
                    return
            except ValueError:
                pass
        await developer(request)

    @app.get("/developer/panel.js", dependencies=[Depends(asset)])
    async def javascript():
        return FileResponse(UI / "panel.js", media_type="text/javascript")

    @app.get("/developer/panel.css", dependencies=[Depends(asset)])
    async def css():
        return FileResponse(UI / "panel.css", media_type="text/css")

    @app.get("/developer/catalog", dependencies=guard)
    async def sources():
        index = json.loads((UI / "capture-layouts.json").read_text(encoding="utf-8"))
        recorded = {meta["scheme"] + "/" + meta["role"]: name for name, meta in reversed(tuple(index.items()))
                    if meta["action"] == "new"}
        wire = {"id": "wire", "name": "按方案与角色查看实测 JSON", "group": "历史实录"}
        if node:
            return {"sources": [{"id": "project", "name": node.config.project.get("name") or node.config.project_id,
                                 "group": "当前课题方案"}, {"id": "executions", "name": "本轮执行规范（发送前）", "group": "执行实例"}, wire],
                    "projects": [], "recorded_roles": recorded}
        library = await asyncio.to_thread(agent_profiles.catalog)
        sources = [{"id": "scheme/blank", "name": "空白方案", "group": "内置方案"}]
        for field, group in (("templates", "方案模板"), ("profiles", "已保存方案")):
            sources.extend({"id": "scheme/" + row["id"], "name": row["name"], "group": group}
                           for row in library[field] if row["id"] != "blank")
        sources.extend([{"id": "starters", "name": "常用角色模板", "group": "工作台"},
                        {"id": "framework", "name": "会话自动插入段", "group": "工作台"}, wire])
        return {"sources": sources, "projects": await asyncio.to_thread(_projects), "recorded_roles": recorded}

    @app.post("/developer/open", dependencies=guard)
    async def open_project(request: Request):
        from .onboarding import launch, opening, resolve_folder
        if node:
            raise HTTPException(404)
        data = await body(request)
        root = await asyncio.to_thread(resolve_folder, data.get("key"))
        async with opening(root):
            result = await launch(root)
        return {"url": result["url"]}

    @app.get("/developer/documents", dependencies=guard)
    async def documents(source: str):
        if source == "wire":
            return {"items": await asyncio.to_thread(_wire_samples)}
        if not node:
            return {"items": await asyncio.to_thread(_documents, source)}
        if source == "executions":
            items = []
            for instance in node.runtime.list_instances(include_history=False):
                eid = instance.get("current_execution")
                if eid:
                    record = node.runtime.get_execution(eid)
                    spec = record["spec"]
                    if not any(k in spec for k in ("prompt", "input_messages", "system_prompt")):
                        continue
                    envelope = {key: spec[key] for key in ("session", "executor", "model", "instance_id", "role_id",
                                "flow_id", "step_id", "system_prompt", "prompt", "input_messages", "tools") if key in spec}
                    layout = spec.get("instruction_layout", ())
                    system = spec.get("system_prompt", "")
                    parts = _layout_sections(system, layout)
                    tasks = ([{"title": "本轮任务输入", "text": spec["prompt"]}] if spec.get("prompt") else [])
                    tasks.extend({"title": m["role"], "text": m["content"]} for m in spec.get("input_messages", ()))
                    items.append({"name": eid, "label": spec["role_id"] + " · " + eid, "kind": record["status"],
                                  "editable": False, "uses": [spec["instance_id"], spec["session"]["action"]],
                                  "role": spec["role_id"], "sections": parts, "task_inputs": tasks,
                                  "text": json.dumps(envelope, ensure_ascii=False, indent=2)})
            return {"items": items}
        if source != "project":
            raise HTTPException(404)
        cfg = node.config
        rows = await asyncio.to_thread(prompts.prompt_index, cfg)
        return {"items": [{**r, "version": cfg.version} for r in rows.values()] + await asyncio.to_thread(_previews, cfg, True),
                "can_publish": bool(node.network and node.network.can_publish_common)}

    @app.post("/developer/documents", dependencies=guard)
    async def change(request: Request):
        data = await body(request)
        source, name = data.get("source"), data.get("name")
        if not isinstance(source, str) or not isinstance(name, str) or "text" not in data:
            raise ResearchError("invalid_prompt", "请选择提示词并提交正文")
        value, expected = data["text"], data.get("version")
        if node:
            if source != "project" or not isinstance(value, str) or not value.strip():
                raise ResearchError("invalid_prompt", "请提交当前课题提示词正文")
            cfg = node.config
            row = (await asyncio.to_thread(prompts.prompt_index, cfg)).get(name)
            if not row or not row["editable"]:
                raise HTTPException(403, "该项只读")
            if data.get("publish") is True:
                if not node.network or not node.network.can_publish_common:
                    raise HTTPException(403, "仅发布节点可发布共同配置")
                return await node.publish_config({name: value}, expected)
            return await node.edit_config({name: value}, expected)
        def save():
            row = _defaults(source).get(name)
            if not row or not row["editable"]:
                raise HTTPException(403, "该项只读")
            return prompts.save_override(source, name, row["text"], expected, value)
        return await asyncio.to_thread(save)
