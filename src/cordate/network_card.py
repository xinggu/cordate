"""Read-only readiness checks, followed by an explicit, complete node-card update."""

from .config import load_project, workbench
from .config.loader import validate_node_profile
from .config.sources import workspace_root
from .errors import ResearchError
from .node_info import NodeInfo
from .spaces import location, load_spaces, profile_path

CONTACTS = ("owner_email", "owner_phone", "owner_wechat")
LABELS = {
    "display_name": "节点名称",
    "owner_name": "联系人",
    "contact": "联系方式（邮箱、电话或微信任选一项）",
}


def missing(profile):
    result = [k for k in ("display_name", "owner_name") if not profile.get(k, "").strip()]
    if not any(profile.get(k, "").strip() for k in CONTACTS):
        result.append("contact")
    return result


def require(root=None, supplied=None, *, use_defaults=False, config=None, remember=True):
    """With no input this never creates a UID, project folder, lock, or preference DB."""
    if supplied is not None and not isinstance(supplied, dict):
        raise ResearchError("invalid_node_profile", "节点名片应为字段对象")
    fields = {
        key: value.strip() if isinstance(value, str) else value for key, value in (supplied or {}).items()
    }
    if root is not None:
        root = workspace_root(root)
        config = config or load_project(root)
        if "network" not in config.project:
            return {}
        initial = config.deployment.get("node_profile", {})
        identity = location(root)[0] / ".cordate" / "node-info.json"
    for _ in range(4):
        settings = workbench.preferences()
        defaults = settings["profile"]
        if root is None:
            current = defaults
        elif identity.exists():
            current = NodeInfo.read_existing(root).profile(initial)
        else:
            current = initial
        candidate = dict(current)
        if use_defaults:
            for k in missing(candidate):
                for field in CONTACTS if k == "contact" else (k,):
                    if defaults.get(field):
                        candidate[field] = defaults[field]
        candidate.update(fields)
        for field in (*CONTACTS, "display_name", "owner_name", "description"):
            if candidate.get(field) == "":
                candidate.pop(field)
        invalid = {}
        for key, value in list(candidate.items()):
            try:
                validate_node_profile({key: value})
            except ResearchError as exc:
                invalid[key] = exc.message
                candidate.pop(key)
        needed = missing(candidate)
        if needed or invalid:
            details = {
                "missing": needed,
                "invalid": invalid,
                "profile": dict(current),
                "defaults": defaults,
                "scope": "project" if root is not None else "default",
            }
            labels = [LABELS[k] for k in needed]
            if invalid:
                labels.extend(
                    {"owner_email": "联系邮箱", "owner_phone": "联系电话", "owner_wechat": "微信号"}.get(k, k)
                    for k in invalid
                )
            raise ResearchError(
                "node_profile_required", "联网前请补充或修正：" + "、".join(dict.fromkeys(labels)), details
            )
        if candidate == current or not remember:
            return candidate
        try:
            if root is None:
                workbench.save({**settings, "profile": candidate})
            else:
                NodeInfo(root).update(candidate, expected=current, default=initial)
            return candidate
        except ResearchError as exc:
            if exc.code != "version_conflict":
                raise
    raise ResearchError("version_conflict", "名片刚被其他入口更新，请重试")


def require_open(root, supplied=None, *, use_defaults=False):
    """Starting a topic can also bring its selected secondary configuration online."""
    root = workspace_root(root)
    card = require(root, supplied, use_defaults=use_defaults)
    project, key = location(root)
    catalog = load_spaces(project)
    if catalog and root == project and catalog["execution"]["space"] != catalog["primary"]:
        active = profile_path(project, catalog["execution"]["space"])
        return require(active, supplied, use_defaults=use_defaults) or card
    return card
