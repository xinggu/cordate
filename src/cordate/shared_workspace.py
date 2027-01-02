"""Host-mode shared work directories for software engineering collaboration.

These directories are local to the node and intentionally outside Cordate's
state storage.  They are a collaboration convention for trusted ``host``
executors, not an operating-system sandbox.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .errors import ResearchError

MODES = ("read_only", "read_write")
DEFAULT_MODE = "read_write"
PROTECTED_DIRS = (
    ".cordate",
    "research-state",
    "agent-profiles",
    "inputs",
    "originals",
    "shared-folder",
    "config",
)
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _error(message, path):
    raise ResearchError("config_invalid", message, {"path": path})


def _project_root(root):
    return Path(root).expanduser().resolve()


def env_name(name):
    """Return the stable environment variable for one logical folder name."""
    return "CORDATE_SHARED_" + re.sub(r"[^A-Za-z0-9]+", "_", name).upper().strip("_")


def _resolve_path(root, value, path):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        _error("共享目录路径须为非空字符串", path)
    root = _project_root(root)
    raw = Path(value).expanduser()
    candidate = raw if raw.is_absolute() else root / raw
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        _error("无法解析共享目录路径", path)
    if resolved == root or root.is_relative_to(resolved):
        _error("共享目录不能是课题目录本身或其上级目录", path)
    for name in PROTECTED_DIRS:
        protected = (root / name).resolve(strict=False)
        if resolved == protected or resolved.is_relative_to(protected):
            _error("共享目录不能位于 Cordate 状态、配置或同步目录内", path)
    return resolved


def compile_folders(root, declared, path="deployment.shared_folders"):
    """Validate and normalize the node-local shared folder declarations."""
    if declared is None:
        return {}
    if not isinstance(declared, dict):
        _error("shared_folders 须为映射", path)
    folders = {}
    env_names = {}
    for name, value in declared.items():
        label = path + "." + str(name)
        if not isinstance(name, str) or not NAME.fullmatch(name):
            _error("共享目录标识只能包含字母、数字、下划线、点和短横线", label)
        if not isinstance(value, dict):
            _error("共享目录定义须为对象", label)
        unknown = set(value) - {"path", "mode", "description"}
        if unknown:
            _error("共享目录包含未知字段: " + ", ".join(sorted(unknown)), label)
        if "path" not in value:
            _error("共享目录缺少 path", label + ".path")
        mode = value.get("mode", DEFAULT_MODE)
        if mode not in MODES:
            _error("共享目录 mode 只能是 read_write 或 read_only", label + ".mode")
        description = value.get("description")
        if description is not None and (not isinstance(description, str) or not description.strip()):
            _error("共享目录 description 须为非空字符串", label + ".description")
        resolved = _resolve_path(root, value["path"], label + ".path")
        env = env_name(name)
        if env in env_names:
            _error("共享目录标识生成的环境变量重复: " + env, label)
        env_names[env] = name
        folder = {
            "name": name,
            "path": str(resolved),
            "mode": mode,
            "env": env,
        }
        if description is not None:
            folder["description"] = description.strip()
        folders[name] = folder
    return folders


def validate_group_names(declared, folders, path):
    """Validate a group's logical shared-folder grant list."""
    if declared is None:
        return None
    if not isinstance(declared, list) or any(not isinstance(item, str) for item in declared):
        _error("shared_folders 须为共享目录标识列表", path)
    if len(set(declared)) != len(declared):
        _error("shared_folders 不能重复", path)
    for name in declared:
        if name not in folders:
            _error("未知的共享目录: " + name, path)
    return list(declared)


def resolve_for_group(config_root, deployment, group, environment):
    """Return normalized folders granted to a group in a host execution."""
    if environment != "host":
        return []
    names = group.get("shared_folders") or []
    declared = deployment.get("shared_folders") or {}
    result = []
    for name in names:
        folder = declared.get(name)
        if isinstance(folder, dict):
            result.append(
                {
                    key: folder[key]
                    for key in ("name", "path", "mode", "env", "description")
                    if key in folder
                }
            )
    return result


def for_resolved(resolved):
    """Shared folders attached to a resolved execution configuration."""
    if not isinstance(resolved, dict):
        return []
    execution = resolved.get("execution") if isinstance(resolved.get("execution"), dict) else {}
    if execution.get("environment", "isolated") != "host":
        return []
    folders = resolved.get("shared_folders")
    return list(folders) if isinstance(folders, list) else []


def ensure_directory(folder):
    """Create/check a granted host directory without following an unexpected leaf."""
    path = Path(folder["path"])
    try:
        if path.is_symlink():
            raise ResearchError(
                "shared_folder_unavailable",
                "共享目录不能是符号链接: " + str(path),
                {"name": folder.get("name")},
            )
        if path.exists():
            if not path.is_dir():
                raise ResearchError(
                    "shared_folder_unavailable",
                    "共享目录路径不是目录: " + str(path),
                    {"name": folder.get("name")},
                )
            return path
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ResearchError(
            "shared_folder_unavailable",
            "无法创建或访问共享目录: " + str(path),
            {"name": folder.get("name"), "reason": type(exc).__name__},
        ) from exc
    return path


def environment(folders):
    """Environment variables exposed to a granted host execution."""
    return {
        folder["env"]: folder["path"]
        for folder in folders
        if isinstance(folder, dict)
        and isinstance(folder.get("env"), str)
        and isinstance(folder.get("path"), str)
    }


def prompt_text(folders):
    """Model-facing description of the granted host shared directories."""
    lines = [
        "## 共享工作目录（host 模式）",
        "以下本机目录由操作员显式共享给本实例；它们与实例私有 workspace 并存，"
        "适合软件开发、编译、测试和 Git 协作。",
    ]
    for folder in folders:
        mode = "只读" if folder.get("mode") == "read_only" else "读写"
        detail = f"- `{folder['name']}`（{mode}）：`{folder['path']}`；环境变量 `{folder['env']}`"
        if folder.get("description"):
            detail += f"；{folder['description']}"
        lines.append(detail)
    lines.extend(
        [
            "这是协作约定，不是安全沙箱：host 模式仍可访问本机账户允许的其他路径。"
            "请只在获准的共享目录和本实例私有 workspace 中工作，不要修改 Cordate 的状态、配置、日志或凭据。",
            "大型工程建议在共享目录中使用共享 Git 仓库；每个编码任务使用独立分支或 worktree，"
            "避免多个智能体同时改写同一工作树。",
        ]
    )
    return "\n".join(lines)


def summary(config, *, include_paths=False):
    """Read-only projection for the workbench summary."""
    declared = config.deployment.get("shared_folders") or {}
    if not declared:
        return []
    grants = {}
    for group_id, group in config.groups.items():
        names = group.get("shared_folders") or []
        for name in names:
            grants.setdefault(name, []).append(group_id)
    rows = []
    for name, folder in declared.items():
        row = {
            "name": name,
            "mode": folder.get("mode", DEFAULT_MODE),
            "description": folder.get("description"),
            "groups": sorted(grants.get(name, [])),
            "host_only": True,
        }
        if include_paths:
            row["path"] = folder.get("path")
        rows.append(row)
    return rows


def env_json(env):
    """Stable description helper for tests and diagnostics (not a tool API)."""
    return json.dumps(env, ensure_ascii=False, sort_keys=True)
