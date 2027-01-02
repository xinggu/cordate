"""Create, join and reopen local projects from a workbench homepage."""
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from contextlib import asynccontextmanager
from pathlib import Path
import re
import importlib.util
import subprocess
import sys
import threading
import uuid

import httpx
import yaml
from fastapi import Request

from ..app import ProjectLock
from ..config import agent_profiles, workbench
from ..config.loader import validate_output_language
from ..config.sources import local_directory, profile_library
from ..errors import ResearchError
from .. import network_card
from ..network import join_token
from ..util import digest, file_stamp
from . import projects
from .library import body

KEY = re.compile(r"(?:project-[a-f0-9]{32}|joined-[a-f0-9]{64})")


def managed_root(key):
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise ResearchError("invalid_project", "无效的本地项目编号")
    root = profile_library().parent / "projects" / key
    if root.is_symlink():
        raise ResearchError("invalid_project", "本地项目目录无效")
    return root


def storage_locations():
    prefs = workbench.preferences()
    builtin = profile_library().parent / "projects"
    return {
        "system": str(builtin),
        "parents": [
            str(builtin),
            *(
                p
                for p in prefs.get("project_paths", [])
                if p != str(builtin) and not (Path(p) / "project.yaml").exists()
            ),
        ],
        "paths": prefs.get("project_paths", []),
        "default": prefs.get("project_home") or str(builtin),
    }


def destination_for(key, parent=None, *, reserve=False):
    """Bind a create/join request to its chosen parent across retries and preference changes."""
    builtin = managed_root(key)
    locations = storage_locations()
    if parent is not None and (not isinstance(parent, str) or not Path(parent).expanduser().is_absolute()):
        raise ResearchError("project_location", "保存位置应为已登记的绝对路径")
    selected = str(Path(parent).expanduser().resolve()) if parent else locations["default"]
    allowed = {locations["system"], *locations["paths"]}
    dbpath = workbench._database()
    if reserve or dbpath.exists():
        if reserve:
            dbpath.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(dbpath)) as db, db:
            if reserve:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS project_destinations(key TEXT PRIMARY KEY,parent TEXT NOT NULL)"
                )
            table = db.execute("SELECT 1 FROM sqlite_master WHERE name='project_destinations'").fetchone()
            prior = (
                db.execute("SELECT parent FROM project_destinations WHERE key=?", (key,)).fetchone()
                if table
                else None
            )
            if prior:
                if parent and prior[0] != selected:
                    raise ResearchError("version_conflict", "同一创建或加入请求已选定其他保存位置")
                selected = prior[0]
            elif builtin.exists():
                selected = str(builtin.parent)
            if selected not in allowed:
                raise ResearchError("project_location", "原保存位置未登记，请在科研项目目录设置中检查")
            if selected != locations["system"] and (
                not Path(selected).is_dir() or (Path(selected) / "project.yaml").exists()
            ):
                raise ResearchError("project_location", "保存位置离线或指向已有课题，请选择可用的父目录")
            if reserve and not prior:
                db.execute("INSERT INTO project_destinations VALUES(?,?)", (key, selected))
    if selected not in allowed or selected != locations["system"] and not Path(selected).is_dir():
        raise ResearchError("project_location", "请选择已登记且在线的项目保存位置")
    root = Path(selected) / key
    if root.is_symlink():
        raise ResearchError("unsafe_path", "项目目录不能是符号链接")
    return root


def folder_key(root):
    root = Path(root).resolve()
    if root.parent == profile_library().parent / "projects" and KEY.fullmatch(root.name):
        return root.name
    return "dir-" + digest(str(root))


_discovery_cards = {}


def project_directory_report(settings=None):
    global _discovery_cards
    previous, refreshed = _discovery_cards, {}
    settings = workbench.preferences() if settings is None else settings
    found = {}
    directories = []
    for name in settings.get("project_paths", []):
        base = Path(name)
        row = {"path": name, "status": "available", "projects": [], "issues": []}

        def inspect(candidate):
            if not (candidate / "project.yaml").is_file():
                return
            if candidate.is_symlink() or (candidate / "project.yaml").is_symlink():
                return
            try:
                card = _saved_card(candidate, previous, refreshed)
                if card is None:
                    raise ValueError("缺少有效的课题标识或方案")
                info = candidate.stat()
                identity = (info.st_dev, info.st_ino)
                entry = found.setdefault(
                    identity, {"key": folder_key(candidate), "path": str(candidate), **card}
                )
                row["projects"].append(
                    {k: entry[k] for k in ("key", "name", "path", "project_id", "node_id")}
                )
            except (ValueError, OSError, ResearchError, yaml.YAMLError) as exc:
                row["issues"].append({"path": str(candidate), "message": str(exc)})

        try:
            if base.is_symlink():
                raise OSError("登记目录已变成符号链接")
            inspect(base)
            with os.scandir(base) as children:
                for child in sorted(children, key=lambda item: item.name):
                    if child.is_dir(follow_symlinks=False):
                        inspect(Path(child.path))
        except OSError as exc:
            row.update(status="unavailable", message=str(exc))
        row["count"] = len(row["projects"])
        directories.append(row)
    _discovery_cards = refreshed
    return {"directories": directories, "locations": storage_locations(), "projects": list(found.values())}


def resolve_folder(key):
    if isinstance(key, str) and KEY.fullmatch(key):
        root = managed_root(key)
        if root.is_dir():
            return root
    for entry in project_directory_report()["projects"]:
        if entry["key"] == key:
            return Path(entry["path"])
    for entry in projects.running(with_roots=True):
        if entry.get("root") and folder_key(entry["root"]) == key:
            return Path(entry["root"])
    raise ResearchError("project_missing", "找不到此本机项目，请检查项目目录和磁盘连接")


def _card_identity(root):
    try:
        info = json.loads((root / ".cordate/node-info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return info if isinstance(info, dict) and isinstance(info.get("uid"), str) else {}


_saved_cards = {}


def _saved_card(root, previous, refreshed):
    topic_path = root / "project.yaml"
    config_dir = local_directory(root)
    agents_path = config_dir / "agents.yaml"
    if agents_path.is_symlink() or topic_path.is_symlink():
        raise ResearchError("unsafe_path", "课题或方案清单不能是符号链接")
    if not agents_path.exists() and not (root / ".cordate/spaces.json").exists():
        from ..config.sources import REFERENCE, reference_directory

        if (config_dir / REFERENCE).is_file():
            _, base = reference_directory(config_dir)
            agents_path = base / "agents.yaml" if (base / "agents.yaml").is_file() else base / "project.yaml"
        else:
            agents_path = topic_path

    def signature():
        import stat
        from ..config.loader import MAX_FILE_BYTES

        topic_info = topic_path.lstat()
        agents_info = agents_path.lstat()
        if any(
            not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES
            for info in (topic_info, agents_info)
        ):
            raise ResearchError("invalid_project", "课题或方案清单过大或不是普通文件")
        return file_stamp(topic_info), agents_path, file_stamp(agents_info)

    stamp = signature()
    cached = previous.get(root)
    if cached is not None and cached[0] == stamp:
        refreshed[root] = cached
        return cached[1]
    topic = yaml.safe_load(topic_path.read_bytes())
    if (
        isinstance(topic, dict)
        and isinstance(topic.get("project"), dict)
        and "deployment" in topic
        and "id" not in topic
    ):
        legacy = topic
        topic = topic["project"]
    else:
        legacy = topic
    if not isinstance(topic, dict) or not isinstance(topic.get("id"), str):
        return None
    config = legacy if agents_path == topic_path else yaml.safe_load(agents_path.read_bytes())
    if not isinstance(config, dict) or not isinstance(config.get("deployment"), dict):
        return None
    deployment = config.get("deployment") if isinstance(config, dict) else None
    if not isinstance(deployment, dict):
        deployment = {}
    node_id = deployment.get("node_id")
    scheme_name = config.get("name")
    wf = config.get("workflow")
    has_workflow = isinstance(wf, dict) and isinstance(wf.get("tasks"), dict) and bool(wf["tasks"])
    card = {
        "project_id": topic["id"],
        "name": topic.get("name") or topic["id"],
        "node_id": node_id if isinstance(node_id, str) else None,
        "profile": projects.card_profile(deployment.get("node_profile", {})),
        "scheme_name": scheme_name.strip() if isinstance(scheme_name, str) and scheme_name.strip() else None,
        "has_workflow": has_workflow,
        "networked": bool(topic.get("network")),
    }
    if signature() == stamp:
        refreshed[root] = (stamp, card)
    return card


def project_list():
    global _saved_cards
    previous, refreshed = _saved_cards, {}
    active = projects.running(with_roots=True)
    for item in active:
        if item.get("root"):
            root_path = Path(item["root"])
            info = _card_identity(root_path)
            if info.get("uid") == item.get("uid") and "profile" in info:
                item["profile"] = projects.card_profile(info["profile"], item["profile"])
            try:
                meta = _saved_card(root_path, previous, refreshed)
            except (OSError, ValueError, yaml.YAMLError, ResearchError):
                meta = None
            if meta:
                for key in ("scheme_name", "has_workflow", "networked"):
                    if meta.get(key) is not None:
                        item[key] = meta[key]
    for item in active:
        if item.get("root"):
            item.update(folder_key=folder_key(item["root"]), folder_path=item["root"])
    live_dirs = {item.pop("root", None) for item in active}
    live_uids = {
        (item["project_id"], item["uid"])
        for item in active
        if item.get("uid") and not item.get("folder_path")
    }
    parent = profile_library().parent / "projects"
    roots = {p for p in parent.glob("*") if KEY.fullmatch(p.name)}
    roots.update(Path(p["path"]) for p in project_directory_report()["projects"])
    previous = {**previous, **_discovery_cards}

    def directory_id(path):
        try:
            info=Path(path).stat()
            return (info.st_dev,info.st_ino) if info.st_ino else str(path)
        except OSError:
            return str(path)
    seen={directory_id(p) for p in live_dirs if p}
    for root in sorted(roots):
        identity_key=directory_id(root)
        if identity_key in seen or root.is_symlink():
            continue
        try:
            card = _saved_card(root, previous, refreshed)
            if card is None:
                continue
            identity = _card_identity(root)
            if (card["project_id"], identity.get("uid")) in live_uids:
                continue
            seen.add(identity_key)
            active.append({**card, "uid":identity.get("uid"), "local_key":folder_key(root),"folder_key":folder_key(root),"folder_path":str(root),
                           "profile":projects.card_profile(identity.get("profile"), card["profile"])})
        except (OSError, ValueError, yaml.YAMLError, ResearchError):
            continue
    # Keep only cards seen on this pass. Concurrent readers use a completed snapshot.
    _saved_cards = refreshed
    from ..node_info import display_names
    groups = {}
    for item in active:
        groups.setdefault(item["project_id"], []).append(item)
    for members in groups.values():
        ids = {i:item["node_id"] or "本地节点" for i,item in enumerate(members)}
        names = display_names({i:item["profile"] for i,item in enumerate(members)},
                              {i:item.get("uid") for i,item in enumerate(members)}, node_ids=ids)
        for i, item in enumerate(members):
            item["node_name"] = names[i]
            item.pop("profile", None)
            item.pop("uid", None)
    return active


@asynccontextmanager
async def opening(root):
    # Different local workbench servers share the same project directories.
    locks = profile_library().parent / "workbench" / "opening"
    deadline = asyncio.get_running_loop().time() + 120
    while True:
        try:
            lock = ProjectLock(locks / root.name)
            break
        except ResearchError:
            if asyncio.get_running_loop().time() >= deadline:
                raise ResearchError("project_busy", "项目正在打开，请稍后重试")
            await asyncio.sleep(.2)
    try:
        yield
    finally:
        lock.close()


def active_node(root):
    return next((entry for entry in projects.running(with_roots=True) if entry.get("root")==str(root)), None)


async def launch(root, *, joining=False):
    if not (root / "project.yaml").is_file():
        raise ResearchError("project_missing", "此项目目录没有研究题目")
    entry = active_node(root)
    child = None
    if entry is None:
        await asyncio.to_thread(network_card.require_open,root)
        # The child owns its port, project lock and endpoint identity, including after the homepage exits.
        child = subprocess.Popen([sys.executable, "-m", "cordate", "run", str(root), "--port", "0", "--open-idle"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
        threading.Thread(target=child.wait, daemon=True).start()
    try:
        deadline = asyncio.get_running_loop().time() + 120
        async with httpx.AsyncClient(trust_env=False, timeout=3) as client:
            while asyncio.get_running_loop().time() < deadline:
                if entry:
                    try:
                        response = await client.get(entry["url"] + "/api/view/status?local_only=true&include_instances=false")
                        if response.is_success:
                            status = response.json()
                            if (status["node_id"] == entry["node_id"] and status["project_id"] == entry["project_id"]
                                    and (not joining or (status["state"]["ready"] and entry["node_id"] in status["member_presence"]))):
                                return {key:entry[key] for key in ("url","project_id","node_id","name","open_path")}
                    except (OSError, httpx.TransportError):
                        pass
                if child is not None and child.poll() is not None:
                    raise ResearchError("node_start_failed", "项目已保存，节点启动失败。可在首页重新打开。")
                await asyncio.sleep(.2)
                entry = active_node(root)
        raise ResearchError("node_not_ready", "项目已保存，节点尚未就绪。请确认发布节点在线后重试。")
    except BaseException:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                await asyncio.to_thread(child.wait, 10)
            except subprocess.TimeoutExpired:
                child.kill()
                await asyncio.to_thread(child.wait)
        raise


def require_network():
    if importlib.util.find_spec("iroh") is None:
        raise ResearchError("missing_iroh", "创建或加入协作项目需要在工作台环境安装 cordate-core[network]")


async def create_workspace(data, scope=None, *, creation=None):
    if set(data)-{"parent","node_profile","use_defaults","participation","output_language"} != {"request_id", "configuration", "problem"}:
        raise ResearchError("invalid_project", "请选择智能体配置并填写研究题目")
    # Older clients created collaborative projects without sending a mode.
    participation = data.get("participation", "network")
    if participation not in ("single_node", "network"):
        raise ResearchError("invalid_project", "请选择本地项目或联网项目")
    if "output_language" in data:
        validate_output_language(data["output_language"], "output_language")
    key = agent_profiles._request_key(data)
    root=destination_for("project-"+key,data.get("parent"))
    network = participation == "network"
    profile = {}
    if network:
        profile = await asyncio.to_thread(network_card.require, root if root.is_dir() else None,
                                          data.get("node_profile"), use_defaults=data.get("use_defaults") is True)
        require_network()
    async with opening(root):
        root=destination_for("project-"+key,data.get("parent"),reserve=True)
        request = {"problem": data["problem"], "request_id": key}
        if "output_language" in data:
            request["output_language"] = data["output_language"]
        await asyncio.to_thread(agent_profiles.create_task, data["configuration"],
                                request, scope, workspace=True,
                                participation=participation, parent=root.parent, node_profile=profile, creation=creation)
        return await launch(root, joining=network)


async def join_workspace(data):
    token = data.get("token")
    if not isinstance(token, str) or set(data)-{"parent","node_profile","use_defaults"} != {"token"}:
        raise ResearchError("invalid_join_token", "请粘贴项目邀请码")
    token = token.strip()
    try:
        info=join_token.decode(token)
    except ResearchError:
        await asyncio.to_thread(network_card.require,None,data.get("node_profile"))
        raise
    key="joined-" + digest([info["project"],info["contact"]["public_key"],info["secret"]])
    root=destination_for(key,data.get("parent"))
    profile=await asyncio.to_thread(network_card.require,root if root.is_dir() else None,data.get("node_profile"),use_defaults=data.get("use_defaults") is True)
    require_network()
    async with opening(root):
        root=destination_for(key,data.get("parent"),reserve=True)
        if not root.exists():
            await join_token.join_with_token(token, root, node_id="node-" + uuid.uuid4().hex[:16], execution_source=None, idle=True,node_profile=profile)
        return await launch(root, joining=True)


def register_project_actions(app, authorize):
    @app.post("/api/workbench/projects/create")
    async def create_project(request: Request):
        scope = authorize(request)
        return await create_workspace(await body(request),scope)

    @app.post("/api/workbench/projects/join")
    async def join(request: Request):
        authorize(request)
        return await join_workspace(await body(request))

    @app.post("/api/workbench/projects/{key}/open")
    async def reopen(key: str, request: Request):
        authorize(request)
        root = resolve_folder(key)
        if not active_node(root):
            data=await body(request) if request.headers.get("content-length")!="0" and (request.headers.get("content-type") or request.headers.get("transfer-encoding")) else {}
            await asyncio.to_thread(network_card.require_open,root,data.get("node_profile"),use_defaults=data.get("use_defaults") is True)
        async with opening(root):
            return await launch(root)
