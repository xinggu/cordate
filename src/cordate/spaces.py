"""Project-owned agent configurations, separate material stores and pinned project inputs."""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from functools import lru_cache
from pathlib import Path

from .errors import ResearchError
from .config.sources import atomic_write

PROFILES = "agent-profiles"
STATE = "research-state"
INPUTS = "inputs"
ORIGINALS = "originals"
PROGRESS = "progress"
INSTANCE_FILES = "instance-files"
SHARED_FOLDER = "shared-folder"
PRIVATE_PROFILES = "spaces"
CONFIG_BACKUP = "config-backup"
CATALOG = ".cordate/spaces.json"
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")


def load_spaces(root):
    path = Path(root) / CATALOG
    if not path.exists():
        if os.path.lexists(Path(root) / ".research-agent"):
            raise ResearchError("incompatible_workspace", "此目录是旧版课题归档，请使用新的 Cordate 课题目录。")
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ResearchError("invalid_workspace", "Cannot read the project workspace catalog") from exc
    if (not isinstance(doc, dict) or doc.get("format") != 1 or not isinstance(doc.get("profiles"), dict)
            or not isinstance(doc.get("primary"), str) or doc["primary"] not in doc["profiles"]):
        raise ResearchError("invalid_workspace", "Invalid project workspace catalog")
    for key, profile in doc["profiles"].items():
        check_key(key)
        if not isinstance(profile, dict):
            raise ResearchError("invalid_workspace", "Invalid agent configuration entry")
    selections = [doc.get("execution")]
    if doc.get("pending") is not None:
        selections.append(doc["pending"])
    for run in selections:
        if (not isinstance(run, dict) or not isinstance(run.get("space"), str)
                or run["space"] not in doc["profiles"] or run.get("mode") not in ("continuous", "idle", "input")):
            raise ResearchError("invalid_workspace", "Invalid project execution configuration")
    return doc


def check_key(key):
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise ResearchError(
            "invalid_workspace",
            "智能体配置标识只能包含英文字母、数字、下划线、点和短横线，并以英文字母或数字开头",
        )
    return key


def slug_key(value, fallback="primary"):
    text = value if isinstance(value, str) else ""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-._")[:100].lower()
    return check_key(slug or fallback)


def default_key(label=None, template=None):
    """Choose a portable profile directory name from the template or display name."""
    if isinstance(template, str) and KEY.fullmatch(template):
        return check_key(template)
    return slug_key(label, "primary")


def location(root):
    root = Path(root)
    if root.parent.name == PROFILES:
        project = root.parent.parent
        doc = load_spaces(project)
        if doc and root.name in doc["profiles"]:
            return project, root.name
    doc = load_spaces(root)
    return (root, doc["primary"]) if doc else (root, None)


def profile_path(root, key):
    folder = root / PROFILES / check_key(key)
    if folder.is_symlink() or folder.parent.is_symlink() or not folder.resolve().is_relative_to(root.resolve()):
        raise ResearchError("unsafe_path", "配置目录必须位于课题内")
    return folder


@lru_cache(maxsize=32)
def historical_field_orders(root, space, version):
    """Recover display metadata for older snapshots only from their exact source configuration."""
    from .config import load_project
    try:
        config = load_project(profile_path(root,space))
        if config.version == version:
            return {key:tuple(schema["domain_fields"]) for key,schema in config.states.items()}
    except (OSError, ValueError, ResearchError):
        pass
    return {}


def ordered_fields(fields, order):
    return {key:fields[key] for key in dict.fromkeys((*order,*fields)) if key in fields}


def private_directory(root):
    project,key = location(root)
    if key and Path(root)!=project:
        return project/".cordate"/PRIVATE_PROFILES/key
    return Path(root)/".cordate"


def save_catalog(root, doc):
    atomic_write(root / CATALOG,json.dumps(doc,ensure_ascii=False,indent=2).encode())


def write_profile(folder, files):
    from .config.publication import _write_files
    _write_files(folder, {name:data for name,data in files.items() if name!="project.yaml"})


def finish_new_project(staged, config, *, idle=False):
    """Commit a new, unpublished scaffold. Its config/ is disposable build input."""
    label = config.raw.get("name") or config.source_reference.get("template") or "智能体配置"
    key = default_key(label, config.source_reference.get("template"))
    write_profile(profile_path(staged,key), config._files)
    entry = {"name":label}
    if template := config.source_reference.get("template"):
        entry["template"] = template
    (staged/".cordate").mkdir(mode=0o700,exist_ok=True)
    save_catalog(staged,{"format":1,"primary":key,"profiles":{key:entry},
                         "execution":{"space":key,"mode":"idle" if idle else "continuous"}})
    shutil.rmtree(staged/"config")


def organize(root, *, key=None, name=None):
    """Offline migration. A journal permits a restart after the data-directory rename."""
    from .app import ProjectLock
    from .config import load_project
    from .config.sources import snapshot_directory, REFERENCE, CONFIG_DIRS
    root = Path(root).resolve()
    private = root / ".cordate"
    lock = ProjectLock(private/"node.lock")
    try:
        journal = private/"space-migration.json"
        current = load_spaces(root)
        if current and not journal.exists():
            return current
        if journal.exists():
            plan = json.loads(journal.read_text())
        else:
            config = load_project(root)
            label = name or config.raw.get("name") or (config.source_reference or {}).get("template") or "原有智能体配置"
            key = check_key(key) if key is not None else default_key(label, config.source_reference.get("template"))
            src = (root/config.deployment["state_storage"]["directory"]).resolve()
            dst = root/STATE/key
            folder = profile_path(root,key)
            if (not src.is_relative_to(root) or src==root or src in dst.parents or
                    folder.exists() or dst.exists()):
                raise ResearchError("migration_conflict","请检查原状态目录和目标目录，不能覆盖已有材料")
            plan = {"key":key,"name":label,"source":str(src.relative_to(root)),
                    "template":config.source_reference.get("template"),"version":config.version}
            atomic_write(journal,json.dumps(plan,ensure_ascii=False).encode())
        key = check_key(plan["key"])
        folder = profile_path(root,key)
        if not folder.exists():
            config = load_project(root)
            if config.version != plan["version"]:
                raise ResearchError("configuration_changed","迁移准备期间配置已改变")
            folder.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
                staged = Path(tmp)/"profile"
                write_profile(staged,config._files)
                os.replace(staged,folder)
        # Signed publications prepared before the move must still be readable offline.
        if current is None:
            markers=list(private.rglob(REFERENCE))
            if (root/"config"/REFERENCE).exists():
                markers.append(root/"config"/REFERENCE)
            for marker in markers:
                h=json.loads(marker.read_text()).get("snapshot")
                if not isinstance(h,str) or not re.fullmatch(r"[0-9a-f]{64}",h):
                    continue
                dest=private/"config-snapshots"/h
                if dest.is_dir() or not (snapshot_directory()/h).is_dir():
                    continue
                dest.parent.mkdir(exist_ok=True)
                with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
                    staged=Path(tmp)/"files"
                    shutil.copytree(snapshot_directory()/h,staged)
                    os.replace(staged,dest)
        src,dst=root/plan["source"],root/STATE/key
        dst.parent.mkdir(exist_ok=True)
        if src.exists() and src!=dst:
            if dst.exists():
                raise ResearchError("migration_conflict","迁移源和目标同时存在")
            os.replace(src,dst)
        dst.mkdir(exist_ok=True)
        (root/INPUTS/ORIGINALS).mkdir(parents=True,exist_ok=True)
        doc = current or {"format":1,"primary":key,"profiles":{key:{"name":plan["name"]}},
                          "execution":{"space":key,"mode":"continuous"}}
        if plan.get("template"):
            doc["profiles"][key]["template"]=plan["template"]
        save_catalog(root,doc)
        if (root/"config").is_dir():
            backup = private/CONFIG_BACKUP
            if backup.exists():
                raise ResearchError("migration_conflict","旧配置备份已存在")
            os.replace(root/"config",backup)
        elif (root/"agents.yaml").is_file():
            backup=private/CONFIG_BACKUP
            backup.mkdir(exist_ok=True)
            for child in (*CONFIG_DIRS,"agents.yaml"):
                if (root/child).exists():
                    os.replace(root/child,backup/child)
        journal.unlink(missing_ok=True)
        return doc
    finally:
        lock.close()
