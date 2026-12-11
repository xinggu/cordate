"""Resolve shared profiles and immutable publications with local file overrides."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from threading import local
import tomllib

from cordate.errors import ResearchError
from cordate.util import lock_exclusive

REGISTRY = Path(__file__).resolve().parents[1] / "config_sources.toml"
REFERENCE = "config-source.json"
CONFIG_DIRS = ("states", "characters", "flows", "prompts", "assets", "tools")
PROFILE_METADATA = "profile-info.json"
_profile_locks = local()


def suggested_template(problem):
    if not isinstance(problem, str) or not problem.strip():
        return None
    rules = Path(__file__).resolve().parents[1] / "web/static/project-defaults.json"
    rule = json.loads(rules.read_text(encoding="utf-8"))
    for candidate in (rule, *rule.get("teams", [])):
        if any(re.search(pattern, problem, re.IGNORECASE | re.ASCII) for pattern in candidate["patterns"]):
            return candidate["template"]
    return None


def profile_library():
    return snapshot_directory().parent / "agent-profiles"


def is_user_template(name):
    return isinstance(name, str) and re.fullmatch(r"user:[0-9a-f]{32}", name) is not None


@contextmanager
def profile_layout_lock(required=True):
    if not required:
        yield
        return
    root = profile_library()
    if getattr(_profile_locks, "root", None) == root:
        yield
        return
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / ".layout.lock").open("a+b") as lock:
        lock_exclusive(lock.fileno(), blocking=True)
        previous = getattr(_profile_locks, "root", None)
        _profile_locks.root = root
        try:
            _recover_profile_replacement(root)
            yield
        finally:
            _profile_locks.root = previous


def profile_directory_link(path):
    if path.is_symlink():
        return True
    if os.name == "nt":
        try:
            return getattr(path.lstat(), "st_reparse_tag", None) == stat.IO_REPARSE_TAG_MOUNT_POINT
        except FileNotFoundError:
            pass
    return False


def named_profile_directories(library):
    """Index real top-level packages, including old directories named by ID."""
    directories = {}
    if library.is_dir():
        for path in library.iterdir():
            if path.name.startswith(".") or profile_directory_link(path) or not path.is_dir():
                continue
            try:
                metadata = path / PROFILE_METADATA
                if metadata.is_symlink() or not metadata.is_file():
                    continue
                profile = json.loads(metadata.read_text(encoding="utf-8"))["profile"]["id"]
                if not is_user_template(profile) or not (path / "agents.yaml").is_file():
                    continue
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                continue
            key = profile[5:]
            if key in directories:
                raise ResearchError("invalid_profile", "一个版本编号对应多个智能体配置目录")
            directories[key] = path
    return directories


def _recover_profile_replacement(library):
    pending = library / ".replacing-profile"
    if profile_directory_link(pending):
        raise ResearchError("invalid_profile", "智能体配置恢复目录无效")
    if not pending.exists():
        return
    backups = named_profile_directories(pending)
    if set(backups.values()) != set(pending.iterdir()):
        raise ResearchError("invalid_profile", "请检查待恢复的智能体配置", {"path":str(pending)})
    if backups:
        current = named_profile_directories(library)
        for key, backup in backups.items():
            if key in current:
                continue
            original = library / backup.name
            if os.path.lexists(original):
                raise ResearchError("version_conflict", "原配置目录已被占用，待恢复配置仍在隐藏目录中", {"path":str(backup)})
            backup.rename(original)
    shutil.rmtree(pending)


def replace_profile_directory(staged, destination, previous):
    """Publish a validated directory, with recovery if a same-name swap is interrupted."""
    library = destination.parent
    if previous is None:
        staged.rename(destination)
        return
    pending = library / ".replacing-profile"
    pending.mkdir(mode=0o700)
    try:
        previous.rename(pending / previous.name)
        staged.rename(destination)
    finally:
        _recover_profile_replacement(library)


def archived_profile_directory(versions, key):
    bucket = versions / key
    if profile_directory_link(versions) or profile_directory_link(bucket):
        raise ResearchError("invalid_profile", "智能体配置版本目录无效")
    try:
        with os.scandir(bucket) as entries:
            packages = [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)
                        and not profile_directory_link(Path(entry.path))
                        and (Path(entry.path) / "agents.yaml").is_file()]
        if len(packages) > 1:
            raise ResearchError("invalid_profile", "一个版本编号对应多个智能体配置目录")
        return next(iter(packages), None)
    except FileNotFoundError:
        pass
    return None


def saved_profile_directory(key):
    """Resolve a revision ID to its current or archived real directory."""
    if not is_user_template("user:" + key):
        raise ResearchError("unknown_template", "无效的智能体配置标识")
    with profile_layout_lock():
        library = profile_library()
        return archived_profile_directory(library / ".versions", key) or named_profile_directories(library).get(key)


def template_directory(name):
    if isinstance(name, str) and name.startswith("path:"):
        from .workbench import discovered_path
        path = discovered_path(name)
        if path is None:
            raise ResearchError("unknown_template", "配置发现目录中已找不到该方案")
        return path
    if is_user_template(name):
        path = saved_profile_directory(name[5:])
        if path is not None and (path / "agents.yaml").is_file():
            return path
        raise ResearchError("unknown_template", "智能体配置不存在")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        raise ResearchError("unknown_template", "Invalid template name")
    name = "research" if name in {"api", "demo"} else name
    directories = tomllib.loads(REGISTRY.read_text(encoding="utf-8"))["directories"]
    if name in directories:
        checkout_default = directories[name] == "../../examples/" + name
        path = (REGISTRY.parent / Path(directories[name]).expanduser()).resolve()
        if path.is_dir() and (not checkout_default or (REGISTRY.parents[2] / "pyproject.toml").is_file()):
            return path
        # Only the source checkout paths shipped in the registry have wheel fallbacks.
        if not checkout_default:
            raise ResearchError("template_missing", "Configured template directory is missing", {"path": str(path)})
    if name in {"research", "blank"}:
        path = REGISTRY.parent / "templates" / name
    else:
        entries = [e for e in importlib.metadata.entry_points(group="cordate.templates") if e.name == name]
        if len(entries) != 1:
            raise ResearchError("unknown_template", "Install the package supplying this template", {"template": name})
        path = Path(entries[0].load()())
    if not path.is_dir():
        raise ResearchError("template_missing", "The installed template directory is missing")
    return path.resolve()


def snapshot_directory():
    location = os.environ.get("XDG_DATA_HOME")
    base = Path(location).expanduser() if location else Path.home() / ".local" / "share"
    return base.resolve() / "cordate" / "config-snapshots"


def content_digest(files):
    """Hash the same ordered names and bytes, in memory or from an installed tree."""
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        if isinstance(data, Path):
            with data.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").digest()
        else:
            checksum = hashlib.sha256(data).digest()
        digest.update(name.encode("utf-8") + b"\0" + checksum)
    return digest.hexdigest()


def owned_snapshots(root):
    if root is not None:
        for base in (Path(root), *Path(root).parents):
            if (base / ".cordate/spaces.json").is_file() or (base / ".cordate/config-snapshots").is_dir():
                return base / ".cordate/config-snapshots"
    return snapshot_directory()


def install_snapshot(files, root=None):
    # All paths and sizes are validated by _write_files before publishing the directory.
    from .publication import _write_files

    key = content_digest(files)
    cache = owned_snapshots(root)
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = cache / key
    if not dest.is_dir():
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            staged = Path(tmp) / "files"
            staged.mkdir(mode=0o700)
            _write_files(staged, files)
            try:
                staged.rename(dest)
            except OSError:
                if not dest.is_dir():  # Another initializer may have installed identical bytes.
                    raise
    return {"snapshot": key}


def state_directory(root, config):
    configured = config.deployment.get("state_storage", {}).get("directory", ".cordate/data")
    return (Path(root) / configured).resolve()


def local_directory(root):
    """New workspaces keep overrides in config/. Standalone profile trees stay readable."""
    from ..spaces import location, profile_path
    project,key = location(root)
    if key:
        return profile_path(project,key)
    local = root / "config"
    if local.is_symlink():
        raise ResearchError("config_source", "Project config directory cannot be a symlink")
    if local.is_dir() and (local / REFERENCE).is_file():
        return local
    return root


def workspace_root(path):
    path = Path(path).expanduser().resolve()
    root = path.parent if path.is_file() else path
    from ..spaces import PROFILES, load_spaces
    if root.parent.name == PROFILES:
        catalog = load_spaces(root.parent.parent)
        if catalog and catalog["primary"] == root.name:
            return root.parent.parent
    if root.name == "config" and (root / REFERENCE).is_file():
        return root.parent
    return root


@contextmanager
def open_config_reference(root):
    marker = root / REFERENCE
    if marker.is_symlink():
        raise ResearchError("config_source", "Configuration reference cannot be a symlink")
    if not marker.exists():
        yield None, None
        return
    if marker.stat().st_size > 4096:
        raise ResearchError("config_source", "Configuration reference is too large")
    ref = json.loads(marker.read_text(encoding="utf-8"))
    with profile_layout_lock(isinstance(ref, dict) and is_user_template(ref.get("template"))):
        yield ref, _reference_directory(root, ref)


def reference_directory(root):
    with open_config_reference(root) as reference:
        return reference


def _reference_directory(root, ref):
    if isinstance(ref, dict) and set(ref) == {"template"} and isinstance(ref["template"],str):
        base = template_directory(ref["template"])
    elif (isinstance(ref, dict) and set(ref) == {"snapshot"} and isinstance(ref["snapshot"], str)
          and re.fullmatch(r"[0-9a-f]{64}", ref["snapshot"])):
        base = owned_snapshots(root) / ref["snapshot"]
    else:
        raise ResearchError("config_source", "Expected one local template name or publication digest")
    entry = "agents.yaml" if is_user_template(ref.get("template")) or str(ref.get("template")).startswith("path:") else "project.yaml"
    if base.is_symlink() or not (base / entry).is_file() or (base / REFERENCE).exists():
        raise ResearchError("config_source", "Shared configuration directory is missing or is itself a reference", {"path":str(base)})
    return base


def config_file_stats(root):
    """Enumerate configuration sources and collect one stat result per regular file."""
    root = Path(root)
    resolved_root = root.resolve()

    def walk(directory, prefix):
        remaining = [(directory, prefix)]
        while remaining:
            directory, prefix = remaining.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    relative = prefix + "/" + name
                    if entry.is_dir():
                        if name in {".git", "__pycache__"}:
                            continue
                        if entry.is_symlink():
                            raise ResearchError("config_invalid", "Unsafe configuration directory", {"path":relative})
                        remaining.append((entry.path, relative))
                    elif name != ".DS_Store" and not name.startswith("._") and not name.endswith(".pyc"):
                        path = Path(entry.path)
                        if entry.is_symlink() and not path.resolve().is_relative_to(resolved_root):
                            raise ResearchError("config_invalid", "Configuration path escapes package", {"path":relative})
                        try:
                            info = entry.stat()
                        except FileNotFoundError as exc:
                            raise ResearchError("config_invalid", "Configuration file is missing", {"path":relative}) from exc
                        if not stat.S_ISREG(info.st_mode):
                            raise ResearchError("config_invalid", "Expected regular configuration file", {"path":relative})
                        yield relative, path, info

    for name in ("project.yaml", "agents.yaml", *CONFIG_DIRS):
        path = root / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if name in CONFIG_DIRS:
            if not stat.S_ISDIR(info.st_mode):
                raise ResearchError("config_invalid", "Expected configuration directory", {"path":name})
            yield from walk(path, name)
        else:
            if not stat.S_ISREG(info.st_mode):
                raise ResearchError("config_invalid", "Unsafe configuration file", {"path":name})
            yield name, path, info


def config_paths(root):
    """Return source paths, checking resolved containment before callers read their contents."""
    resolved_root = root.resolve()
    paths = {}
    for name, path, _ in config_file_stats(root):
        if not path.resolve().is_relative_to(resolved_root) or not path.is_file():
            raise ResearchError("config_invalid", "Configuration path escapes package", {"path":str(path)})
        paths[name] = path
    return dict(sorted(paths.items(), key=lambda item: item[1]))


def write_reference(root, ref):
    root.mkdir(parents=True, exist_ok=True)
    (root / REFERENCE).write_text(json.dumps(ref, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")



def atomic_write(path, content, *, replace=True):
    """Publish a complete file, optionally requiring the destination to be new."""
    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def materialize_workspace(root, files):
    """Install the task documents under the node lock; safe to resume after a crash."""
    local = local_directory(root)
    if local == root:
        return
    legacy = local / "project.yaml"
    topic = root / "project.yaml"
    if legacy.is_symlink() or topic.is_symlink():
        raise ResearchError("config_source", "Unsafe task file")
    if legacy.exists():
        atomic_write(local / "agents.yaml", files["agents.yaml"])
        atomic_write(topic, files["project.yaml"])
        legacy.unlink()
    elif not topic.exists():
        atomic_write(topic, files["project.yaml"])
    if not (local / "agents.yaml").exists():
        atomic_write(local / "agents.yaml", files["agents.yaml"])
