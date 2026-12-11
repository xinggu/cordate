"""Copy a flow and its authored inputs between independent scheme drafts."""
from __future__ import annotations

import base64
import json
import re
import tempfile
from pathlib import Path

from ..errors import ResearchError
from ..util import digest
from . import agent_profiles
from .loader import _read_yaml, _simple_permissions, yaml_bytes
from .publication import _write_files
from .sources import config_paths, content_digest, profile_library


def _root():
    return profile_library() / "flow"


def _materials(step, states):
    permissions = step.get("permissions", {})
    if permissions and not _simple_permissions(permissions, states):
        return list(permissions.values())
    return [permissions]


def _info(directory):
    path = directory / "flow-info.json"
    if directory.is_symlink() or not re.fullmatch("[0-9a-f]{64}", directory.name):
        raise ResearchError("unknown_flow", "公共库中没有这个流程")
    try:
        info = json.loads(agent_profiles._catalog_bytes(path, agent_profiles._catalog_version(path)))
        if (not info["path"].startswith("flows/") or not agent_profiles.DOC_PATH.fullmatch(info["path"])
                or info["summary"]["key"] != directory.name or "owner" not in info):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ResearchError("invalid_flow", "无法读取公共流程资料") from exc
    return info


def catalog(scope):
    root = _root()
    items = []
    for directory in root.iterdir() if root.is_dir() else ():
        if not re.fullmatch("[0-9a-f]{64}", directory.name):
            continue
        try:
            info = _info(directory)
        except ResearchError:
            continue
        if scope is None or info["owner"] == scope:
            items.append(info["summary"])
    return sorted(items, key=lambda item: (item["name"], item["key"]))


def save(data, scope, owner):
    files = agent_profiles.draft_files(data, scope)
    with tempfile.TemporaryDirectory() as temp:
        config = agent_profiles._validate(Path(temp), files)
    flow_id = data.get("flow")
    if not isinstance(flow_id, str) or flow_id not in config.flows:
        raise ResearchError("unknown_flow", "请选择当前配置中的流程")
    path = next(p for p in files if p.startswith("flows/") and Path(p).stem == flow_id and agent_profiles.DOC_PATH.fullmatch(p))
    flow = config.source_document(path)
    package = {path: files[path]}
    materials = set()
    triggers = {}
    for step in flow["steps"]:
        if step.get("prompt"):
            package[step["prompt"]] = files[step["prompt"]]
        for field in ("instruction_assets", "required_assets", "reference_assets"):
            for asset in step.get(field, ()):
                if asset.startswith("assets/"):
                    package[asset] = files[asset]
        for grants in _materials(step, config.states):
            materials.update(grants)
        if "output_material" in step:
            materials.add(step["output_material"])
        if step.get("wait_for"):
            rule = step["wait_for"]["trigger"]
            triggers[rule] = config.triggers[rule]["material"]
            materials.add(triggers[rule])
    key = digest([owner, content_digest(package), triggers] if triggers else [owner, content_digest(package)])
    summary = {"key": key, "name": flow_id, "steps": [s["id"] for s in flow["steps"]],
               "materials": sorted(materials), **({"triggers": triggers} if triggers else {})}
    root = _root()
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        staged = Path(temp) / "flow"
        staged.mkdir()
        _write_files(staged, package)
        (staged / "flow-info.json").write_text(json.dumps({"owner": owner, "summary": summary, "path": path},
                                                        ensure_ascii=False), encoding="utf-8")
        try:
            staged.rename(root / key)
        except OSError:
            if not (root / key).is_dir() or _info(root / key)["summary"] != summary:
                raise
    return summary


def _free_name(stem, occupied):
    name = stem
    index = 1
    while name in occupied:
        index += 1
        suffix = f"_{index}"
        name = stem[:128-len(suffix)] + suffix
    return name


def copy_to_draft(key, data, scope):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ResearchError("unknown_flow", "公共库中没有这个流程")
    directory = _root() / key
    if not directory.is_dir():
        raise ResearchError("unknown_flow", "公共库中没有这个流程")
    info = _info(directory)
    if scope is not None and info["owner"] != scope:
        raise ResearchError("unknown_flow", "公共库中没有这个流程")
    files = agent_profiles.draft_files(data, scope)
    def ids(folder):
        return {Path(p).stem for p in files if p.startswith(folder + "/") and agent_profiles.DOC_PATH.fullmatch(p)}
    mapping = data.get("materials", {})
    needed = info["summary"]["materials"]
    if not isinstance(mapping, dict) or set(mapping) - set(needed):
        raise ResearchError("invalid_flow", "材料对应关系无效")
    mapping = {name: mapping.get(name, name) for name in needed}
    available = ids("states")
    if any(not isinstance(target, str) or target not in available for target in mapping.values()):
        raise ResearchError("invalid_flow", "请为每份流程材料选择当前配置中的对应材料")
    source_rules = info["summary"].get("triggers", {})
    rule_mapping = data.get("triggers", {})
    if not isinstance(rule_mapping, dict) or set(rule_mapping) - set(source_rules):
        raise ResearchError("invalid_flow", "反馈触发规则对应关系无效")
    rules = _read_yaml(files["agents.yaml"], "agents.yaml").get("triggers", {})
    for rule, material in source_rules.items():
        mapped = rule_mapping.get(rule, rule)
        if not isinstance(mapped, str) or rules.get(mapped, {}).get("material") != mapping[material]:
            raise ResearchError("invalid_flow", "请为等待步骤选择对应材料上的触发规则")
    flow_id = _free_name(Path(info["path"]).stem, ids("flows"))
    members = config_paths(directory)

    def member(path):
        if path not in members:
            raise ResearchError("invalid_flow", "公共流程缺少所引用的文件", {"path":path})
        file = members[path]
        return agent_profiles._catalog_bytes(file, agent_profiles._catalog_version(file))
    flow = _read_yaml(member(info["path"]), info["path"])
    flow.pop("name", None)
    for step in flow["steps"]:
        step.pop("name", None)
    documents, attachments, relocated = {}, {}, {}
    for step in flow["steps"]:
        if wait := step.get("wait_for"):
            wait["trigger"] = rule_mapping.get(wait["trigger"], wait["trigger"])
            if isinstance(wait.get("join"), list):
                targets = rules[wait["trigger"]]["roles"]
                if missing := set(wait["join"]) - targets.keys():
                    raise ResearchError("invalid_flow", "目标交接缺少等待步骤指定的角色",
                                        {"path": wait["trigger"], "roles": sorted(missing)})
        for grants in _materials(step, needed):
            renamed = {}
            for name, grant in grants.items():
                target = mapping[name]
                if target in renamed and renamed[target] != grant:
                    raise ResearchError("invalid_flow", "映射到同一材料的步骤权限不同，请分别指定", {"path":target})
                renamed[target] = grant
            grants.clear()
            grants.update(renamed)
        if "output_material" in step:
            step["output_material"] = mapping[step["output_material"]]
        for path in ([step["prompt"]] if "prompt" in step else []) + [
            path for field in ("required_assets", "reference_assets", "instruction_assets") for path in step.get(field, ())
        ]:
            if path in relocated or not path.startswith(("assets/", "prompts/")):
                continue
            content = member(path)
            target = path
            if path.startswith("prompts/") or (path in files and files[path] != content):
                folder, relative = path.split("/", 1)
                target = f"{folder}/{flow_id}/{relative}"
                i = 1
                while target in files:
                    i += 1
                    target = f"{folder}/{flow_id}_{i}/{relative}"
            relocated[path] = target
            if path.startswith("prompts/"):
                # Studio prompt documents use Markdown even for an imported custom prompt filename.
                if not target.endswith(".md"):
                    target += ".md"
                    while target in files:
                        target += ".md"
                    relocated[path] = target
                documents[target] = content.decode("utf-8")
            elif target not in files:
                attachments[target] = base64.b64encode(content).decode("ascii")
            files[target] = content
        if "prompt" in step:
            step["prompt"] = relocated[step["prompt"]]
        for field in ("instruction_assets", "required_assets", "reference_assets"):
            if field in step:
                step[field] = [relocated.get(p, p) for p in step[field]]
    path = f"flows/{flow_id}.yaml"
    files[path] = yaml_bytes(flow)
    with tempfile.TemporaryDirectory() as temp:
        agent_profiles._validate(Path(temp), files)
    documents[path] = flow
    return {"flow": flow_id, "documents": documents, "attachments": attachments}
