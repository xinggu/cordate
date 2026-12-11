"""Local workbench preferences. Independent workbench processes share one revision."""
from contextlib import closing
import hashlib
import json
import os
import stat
from pathlib import Path
import sqlite3

from .sources import profile_library
from ..errors import ResearchError


def _database():
    return profile_library().parent / "workbench" / "preferences.sqlite3"


def preferences():
    path = _database()
    if path.exists():
        with closing(sqlite3.connect(path)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='preferences'").fetchone():
                row = db.execute("SELECT revision, value FROM preferences WHERE id=1").fetchone()
                if row:
                    return {"revision": row[0], **json.loads(row[1])}
    return {"revision": 0, "paths": [], "profile": {}}


def _paths(values, existing):
    if not isinstance(values, list) or len(values) > 64:
        raise ResearchError("invalid_settings", "最多可设置 64 个目录")
    normalized = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value) > 4096:
            raise ResearchError("invalid_settings", "请填写目录的绝对路径")
        path = Path(value.strip()).expanduser()
        if not path.is_absolute():
            raise ResearchError("invalid_settings", "请填写目录的绝对路径")
        try:
            name = str(path) if str(path) in existing else str(path.resolve(strict=True))
            if name not in existing and not Path(name).is_dir():
                raise ValueError
        except (OSError, RuntimeError, ValueError):
            raise ResearchError("invalid_settings", "找不到指定目录", {"path": value}) from None
        normalized.append(name)
    return list(dict.fromkeys(normalized))


def save(data):
    from .loader import validate_node_profile

    if (
        not isinstance(data, dict)
        or not {"revision", "paths", "profile"}
        <= data.keys()
        <= {"revision", "paths", "profile", "project_paths", "project_home"}
        or type(data["revision"]) is not int
    ):
        raise ResearchError("invalid_settings", "工作台设置格式无效")
    current = preferences()
    if data["revision"] != current["revision"]:
        raise ResearchError("version_conflict", "工作台设置已更改，请重新打开设置")
    value = {
        "paths": _paths(data["paths"], current["paths"]),
        "profile": validate_node_profile(data["profile"]),
    }
    project_paths = _paths(
        data.get("project_paths", current.get("project_paths", [])), current.get("project_paths", [])
    )
    project_home = data.get("project_home", current.get("project_home"))
    if project_home is not None and not isinstance(project_home, str):
        raise ResearchError("invalid_settings", "项目默认位置应为绝对路径")
    if project_home:
        if not Path(project_home).expanduser().is_absolute():
            raise ResearchError("invalid_settings", "项目默认位置应为绝对路径")
        project_home = str(Path(project_home).expanduser().resolve(strict=False))
    if project_home and project_home not in project_paths:
        raise ResearchError("invalid_settings", "默认项目保存位置必须是已登记的目录")
    if (
        project_home
        and project_home != current.get("project_home")
        and (Path(project_home) / "project.yaml").is_file()
    ):
        raise ResearchError("invalid_settings", "请选择容纳多个课题的父目录作为默认位置")
    if project_paths:
        value["project_paths"] = project_paths
    if project_home:
        value["project_home"] = project_home
    path = _database()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS preferences(id INTEGER PRIMARY KEY, revision INTEGER, value TEXT)")
        row = db.execute("SELECT revision FROM preferences WHERE id=1").fetchone()
        if (row[0] if row else 0) != data["revision"]:
            raise ResearchError("version_conflict", "工作台设置已更改，请重新打开设置")
        revision = data["revision"] + 1
        db.execute("INSERT OR REPLACE INTO preferences VALUES(1,?,?)", (revision, json.dumps(value)))
    return {"revision":revision, **value}


def _has_manifest(directory):
    try:
        return stat.S_ISREG((directory / "agents.yaml").lstat().st_mode)
    except OSError:
        return False


def _candidates(paths=None, errors=None):
    for name in preferences()["paths"] if paths is None else paths:
        root = Path(name)
        try:
            info = root.lstat()
            if not stat.S_ISDIR(info.st_mode):
                if errors is not None:
                    errors[name] = "路径已不是目录"
                continue
            if _has_manifest(root):
                yield root, info, False
            with os.scandir(root) as children:
                for child in children:
                    try:
                        if child.is_dir(follow_symlinks=False):
                            path = Path(child.path)
                            if _has_manifest(path):
                                info = path.lstat()
                                if stat.S_ISDIR(info.st_mode):
                                    yield path, info, True
                    except OSError:
                        continue
        except OSError as exc:
            if errors is not None:
                errors[name] = str(exc.strerror or "目录暂不可用")
            continue


def _path_key(path):
    try:
        return "path:" + hashlib.sha256(str(path).encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        return None  # The workbench API represents paths as Unicode.


def _identity(path, info):
    return (info.st_dev, info.st_ino) if info.st_ino else path


def discovered(paths=None, errors=None):
    representatives = {}
    for path, info, from_parent in _candidates(paths, errors):
        key = _path_key(path)
        if key is None:
            continue
        # Directory identity merges filesystem aliases for this listing only.
        # Keep path-derived IDs stable across replacement of a drive or directory.
        identity = _identity(path, info)
        rank = (not from_parent, str(path))
        previous = representatives.get(identity)
        if previous is None or rank < previous[0]:
            representatives[identity] = (rank, key, path)
    return {key:path for _,key,path in representatives.values()}


def discovered_path(key):
    # Older workbenches listed every spelling. A still-discoverable spelling
    # remains usable even when another spelling represents it in today's list.
    with closing(_candidates()) as candidates:
        return next((path for path, _, _ in candidates if _path_key(path) == key), None)


def adopted_alias(selected, adopted_keys):
    wanted = set(adopted_keys) | {selected}
    identities = {}
    with closing(_candidates()) as candidates:
        for path, info, _ in candidates:
            key = _path_key(path)
            if key in wanted:
                identities[key] = _identity(path, info)
                if len(identities) == len(wanted):
                    break
    if selected in identities:
        return next((key for key in adopted_keys if identities.get(key) == identities[selected]), None)
    return None

def change_directory(action, path, *, kind="schemes"):
    """A small edit retries against the latest preferences, preserving unrelated fields."""
    if kind=="projects" and action=="default" and not path:
        normalized=None
    elif action not in ({"add","remove","default"} if kind=="projects" else {"add","remove"}) or not isinstance(path,str) or not path.strip():
        raise ResearchError("invalid_settings", "请选择目录和添加或移除操作")
    else:
        directory=Path(path.strip()).expanduser()
        if not directory.is_absolute():
            raise ResearchError("invalid_settings","请填写目录的绝对路径")
        normalized=str(directory.resolve(strict=False))
    key="project_paths" if kind=="projects" else "paths"
    for _ in range(5):
        current = preferences()
        paths = list(current.get(key,[]))
        update={}
        if action == "add":
            if normalized not in paths:
                paths.append(normalized)
        elif action=="default":
            if normalized and normalized not in paths:
                paths.append(normalized)
            update["project_home"]=normalized
        elif normalized in paths:
            paths.remove(normalized)
            if key=="project_paths" and current.get("project_home")==normalized:
                update["project_home"]=None
        if paths == current.get(key,[]) and all(current.get(k)==v for k,v in update.items()):
            return current
        try:
            return save({**current,key:paths,**update})
        except ResearchError as exc:
            if exc.code != "version_conflict":
                raise
    raise ResearchError("version_conflict", "目录正被其他窗口编辑，请重新读取")


def remember_interpreter():
    """Give a copied desktop plugin a runtime even before the first project is created."""
    import sys
    from .sources import atomic_write
    hint = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")/"cordate/workbench-python"
    hint.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    atomic_write(hint,(sys.executable+"\n").encode())


def scan_directories():
    """Report changes since the last explicit scan, shared between local clients."""
    from .agent_profiles import directory_report
    for _ in range(4):
        report = directory_report()
        path = _database()
        path.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if preferences()["revision"] != report["revision"]:
                continue
            db.execute("CREATE TABLE IF NOT EXISTS directory_scan(id INTEGER PRIMARY KEY, inventory TEXT NOT NULL)")
            row=db.execute("SELECT inventory FROM directory_scan WHERE id=1").fetchone()
            before=json.loads(row[0]) if row else {}
            now={p["id"]:p for p in report["profiles"]}
            report.update(first_scan=row is None,added=[p for k,p in now.items() if k not in before],
                          no_longer_visible=[p for k,p in before.items() if k not in now],
                          changed=[p for k,p in now.items() if k in before and before[k]!=p])
            db.execute("INSERT OR REPLACE INTO directory_scan VALUES(1,?)",(json.dumps(now,ensure_ascii=False),))
            return report
    raise ResearchError("version_conflict","发现目录在扫描期间发生变化，请重试")
