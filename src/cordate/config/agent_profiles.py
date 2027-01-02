"""Create reusable native agent configurations independently of a research workspace."""

from __future__ import annotations

import base64
import copy
import binascii
import importlib.metadata
import io
import json
import os
from datetime import datetime, timezone
from functools import lru_cache
import re
import shutil
import stat
import tempfile
import tomllib
import zipfile
from itertools import count
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import NamedTuple
from urllib.parse import urlsplit

from ..errors import ResearchError
from ..util import digest, file_stamp, utc_now
from .loader import SCHEME_NAME, FILE_MATERIAL_KINDS, LEGACY_PROBLEM_PATHS, MAX_FILE_BYTES, STATE_TOOLS, TASK_TOOLS, TASK_MANAGE_TOOLS, CLAIM_TOOLS, AGENT_TOOLS, WORKSPACE_TOOLS, SHARED_TOOLS, _read_yaml, load_project, material_switches, set_material_switches, split_sources, validate_output_language, yaml_bytes
from .scheme_names import rename_scheme
from .status_sources import simplify_status_sources
from .publication import _write_files
from .runtime_defaults import PLUGIN_MODELS, change_runtime, keep_portable_defaults, plugin_model_route, portable_binding, runtime_summary
from .sources import (
    PROFILE_METADATA as METADATA, REGISTRY, archived_profile_directory, atomic_write, config_paths,
    content_digest, is_user_template, named_profile_directories, profile_directory_link,
    profile_layout_lock, profile_library, replace_profile_directory, saved_profile_directory,
    suggested_template, template_directory,
)


BLANK = "blank"
DOC_PATH = re.compile(rf"(?:states|characters|flows)/{SCHEME_NAME.pattern}\.ya?ml$")
NEUTRAL_TOPIC = yaml_bytes({"id": "profile-validation", "problem": ""})
ASSET_READER = Path(__file__).resolve().parents[1] / "templates/research/tools/read_asset.md"


def active_profile(config):
    """Describe this resolved configuration without treating an upstream source as its name."""
    ref = config.source_reference
    template = ref.get("template")
    name = config.raw.get("name")
    if not name and is_user_template(template):
        try:
            with profile_layout_lock():
                name = _library_info(template_directory(template))["profile"]["name"]
        except (KeyError, OSError, ValueError, TypeError, ResearchError):
            pass
    elif not name and template:
        name = template
    upstream = None
    evidence = config._files.get("assets/upstream/manifest.json")
    if evidence:
        try:
            repo = json.loads(evidence)["repository"]
            parsed = urlsplit(repo)
            if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.query:
                upstream = parsed.path.rstrip("/").split("/")[-1].removesuffix(".git")[:120] or None
        except (TypeError, KeyError, ValueError, AttributeError):
            pass
    result = {"name":name, "source":"publication" if "snapshot" in ref else "template" if template else "local",
              "upstream":upstream, "roles":len(config.characters), "flows":len(config.flows),
              "materials":sum(s["scope"]=="shared" for s in config.states.values())}
    if not template:
        from ..spaces import load_spaces, location

        root, key = location(config.root)
        if key and (catalog := load_spaces(root)):
            template = catalog["profiles"][key].get("template")
    if isinstance(template, str) and not template.startswith(("user:", "path:")):
        result["template"] = template
        try:
            source = template_directory(template)
        except ResearchError:
            return result
        result["role_labels"] = _template_labels(config, source, "characters", config.characters)
        result["material_labels"] = _template_labels(config, source, "states", config.states)
    return result


def _template_labels(config, source, directory, definitions):
    """Expose matching public template captions, independently of runtime identifiers."""
    labels = {}
    for key in definitions:
        paths = [f"{directory}/{key}{extension}" for extension in (".yaml", ".yml")]
        current = next((path for path in paths if path in config._files), None)
        original = next((source / path for path in paths if (source / path).is_file()), None)
        if current is None or original is None:
            continue
        try:
            authored = _read_yaml(_catalog_bytes(original, _catalog_version(original)), str(original)).get("name", key)
        except (OSError, ResearchError, AttributeError):
            continue
        if config.source_document(current).get("name", key) == authored and isinstance(authored, str):
            labels[key] = authored
    return labels


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ResearchError("invalid_profile", f"请填写有效的{label}（最多 {limit} 个字符）")
    return value.strip()


def _request_key(data):
    key = data.get("request_id")
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
        raise ResearchError("invalid_profile", "创建请求标识无效，请重新打开创建页")
    return key


class _ManifestSummary(NamedTuple):
    name: str | None
    has_deployment: bool
    trigger_count: int


def _catalog_version(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
        raise ResearchError("invalid_profile", "配置索引文件无效或过大")
    return file_stamp(info)


def _catalog_bytes(path, version):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if file_stamp(os.fstat(stream.fileno())) == version:
            data = stream.read(version[2] + 1)
            if len(data) == version[2] and file_stamp(os.fstat(stream.fileno())) == version:
                return data
    raise ResearchError("configuration_changed", "读取配置时文件发生变化")


def _read_manifest_summary(path, version):
    data = _catalog_bytes(path, version)
    try:
        doc = _read_yaml(data, "agents.yaml")
        if not isinstance(doc, dict):
            return None
        if "name" in doc:
            _text(doc["name"], "智能体配置名称", 120).encode("utf-8")
    except (ResearchError, UnicodeEncodeError):
        return None
    triggers = doc.get("triggers", {})
    count = len(triggers) if isinstance(triggers, (list, dict)) else 0
    return _ManifestSummary(doc.get("name"), isinstance(doc.get("deployment"), dict), count)


_manifest_summary = lru_cache(maxsize=256)(_read_manifest_summary)
_discovery_summaries = {}


def _discovered_templates(paths=None, errors=None):
    from .workbench import discovered
    global _discovery_summaries
    # Publish one complete scan at a time. Each reader checks the file identity
    # itself, so a slow drive never needs to hold a shared lock during I/O.
    previous = _discovery_summaries
    current, templates = {}, []
    for key, directory in sorted(discovered(paths, errors).items(), key=lambda item: str(item[1])):
        manifest = directory / "agents.yaml"
        try:
            version = _catalog_version(manifest)
            cached = previous.get(manifest)
            summary = cached[1] if cached and cached[0] == version else _read_manifest_summary(manifest, version)
        except (OSError, ResearchError) as exc:
            if errors is not None:
                errors[str(manifest)] = str(exc)
            continue
        current[manifest] = (version, summary)
        if summary is not None and summary.has_deployment:
            templates.append({"id":key, "name":summary.name or directory.name, "path":str(directory)})
        elif errors is not None:
            errors[str(manifest)] = "agents.yaml 格式无效或缺少 deployment"
    _discovery_summaries = current
    return templates


def directory_report(settings=None):
    from .workbench import preferences
    settings = preferences() if settings is None else settings
    errors = {}
    entries = _discovered_templates(settings["paths"], errors)
    directories = []
    for name in settings["paths"]:
        root = Path(name)
        def belongs(directory):
            return directory == root or directory.parent == root
        profiles = [e for e in entries if belongs(Path(e["path"]))]
        issues = [{"path":p,"message":message} for p,message in errors.items()
                  if p != name and belongs(Path(p).parent)]
        directories.append({"path":name, "status":"unavailable" if name in errors else "available",
                            "message":errors.get(name), "count":len(profiles), "profiles":profiles, "issues":issues})
    return {"revision":settings["revision"], "directories":directories, "profiles":entries}


def _library_info(directory):
    path = directory / METADATA
    try:
        version = _catalog_version(path)
        info = json.loads(_catalog_bytes(path, version))
    except (OSError, ValueError, RecursionError) as exc:
        raise ResearchError("invalid_profile", "无法读取智能体配置资料") from exc
    if not isinstance(info, dict) or not isinstance(info.get("profile"), dict):
        raise ResearchError("invalid_profile", "智能体配置资料格式无效")
    _text(info["profile"].get("name"), "智能体配置名称", 120)
    try:
        json.dumps(info["profile"], ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise ResearchError("invalid_profile", "智能体配置资料不能用于配置库") from exc
    profile = info["profile"]
    if "updated_at" not in profile:
        # Each legacy revision wrote its own immutable index when it was saved.
        profile["updated_at"] = datetime.fromtimestamp(version[3] / 1e9, timezone.utc).isoformat()
    if not info.get("previous"):
        profile.setdefault("created_at", profile["updated_at"])
    return info


def _dated_profile(info):
    profile = info["profile"]
    if "created_at" in profile:
        return profile
    # Older edited profiles lack a creation time. Follow their saved lineage
    # without treating a missing predecessor as a new creation.
    current = info
    visited = {profile["id"]}
    while is_user_template(previous := current.get("previous")) and previous not in visited:
        visited.add(previous)
        try:
            current = _library_info(template_directory(previous))
        except (OSError, ResearchError):
            break
        if current.get("owner") != info.get("owner") or current["profile"].get("id") != previous:
            break
        if "created_at" in current["profile"]:
            return {**profile, "created_at":current["profile"]["created_at"]}
    return {**profile, "created_at":None}


def catalog(scope=None):
    builtins = set(tomllib.loads(REGISTRY.read_text())["directories"])
    builtins.update(e.name for e in importlib.metadata.entry_points(group="cordate.templates"))
    installed = []
    for name in sorted(builtins):
        try:
            directory = template_directory(name)
            manifest = directory / "agents.yaml"
            try:
                version = _catalog_version(manifest)
            except FileNotFoundError:
                installed.append({"id":name, "name":name})
                continue
            summary = _manifest_summary(manifest, version)
            if summary is not None:
                installed.append({"id":name, "name":summary.name or name})
        except (OSError, ResearchError):
            continue
    if scope is None:
        installed.extend(_discovered_templates())
    profiles = organize_profile_folders(scope)
    return {"templates":installed, "profiles":profiles}


def _folder_name(name):
    # Keep spaces, punctuation and Chinese names as authored where portable.
    component = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name).lstrip(".").rstrip(". ")
    component = component.encode("utf-8")[:240].decode("utf-8", "ignore").rstrip(". ") or "智能体配置"
    if PureWindowsPath(component).is_reserved():
        component = "_" + component
    return component


def _folder_destination(library, name, previous=None):
    for n in count(1):
        folder = name if n == 1 else f"{name}（{n}）"
        if folder.casefold() == "flow" or is_user_template("user:" + folder):
            continue
        destination = library / folder
        if not os.path.lexists(destination):
            return destination
        if previous is not None and not profile_directory_link(destination) and destination.samefile(previous):
            return destination


def organize_profile_folders(scope=None):
    """Move existing current packages into real named folders and retire superseded editions."""
    root = profile_library()
    if not root.is_dir():
        return []
    with profile_layout_lock():
        versions = root / ".versions"
        directories = named_profile_directories(root)
        if profile_directory_link(versions):
            raise ResearchError("invalid_profile", "智能体配置版本目录无效")
        if versions.is_dir():
            for bucket in versions.iterdir():
                if is_user_template("user:" + bucket.name):
                    try:
                        package = archived_profile_directory(versions, bucket.name)
                    except (OSError, ResearchError):
                        continue
                    if package is not None:
                        directories.setdefault(bucket.name, package)
        entries = {}
        superseded = set()
        for key, directory in directories.items():
            try:
                info = _library_info(directory)
            except (OSError, ResearchError):
                continue
            if info["profile"].get("id") != "user:" + key:
                continue
            entries[key] = (directory, info)
            if is_user_template(previous := info.get("previous")) and previous != "user:" + key:
                superseded.add(previous[5:])

        links = {}
        for link in root.iterdir():
            if not profile_directory_link(link):
                continue
            try:
                target = link.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            key = target.parent.name
            if (target.parent.parent != versions or directories.get(key) != target
                    or not re.fullmatch(re.escape(target.name) + r"(?:（\d+）)?", link.name)):
                continue
            links[key] = link
        current = []
        for key, (directory, info) in entries.items():
            if key in superseded:
                continue
            profile = _dated_profile(info)
            if directory.parent != root or directory.name == key:
                if "created_at" not in info["profile"]:
                    info["profile"] = profile
                    atomic_write(directory / METADATA, json.dumps(info, ensure_ascii=False).encode())
                destination = links.pop(key, None)
                if destination is not None:
                    _remove_profile_link(destination)
                else:
                    destination = _folder_destination(root, _folder_name(profile["name"]))
                directory.rename(destination)
                directory = destination
            if scope is None or info.get("owner") == scope:
                if "triggers" not in profile:
                    try:
                        manifest = directory / "agents.yaml"
                        summary = _manifest_summary(manifest, _catalog_version(manifest))
                    except (OSError, ResearchError):
                        continue
                    if summary is None:
                        continue
                    profile["triggers"] = summary.trigger_count
                current.append(profile)
        for key in superseded & entries.keys():
            if key in links:
                _remove_profile_link(links[key])
            shutil.rmtree(entries[key][0])
        if versions.is_dir():
            for bucket in versions.iterdir():
                if is_user_template("user:" + bucket.name) and bucket.is_dir() and not profile_directory_link(bucket):
                    _remove_empty_version_directory(bucket)
            _remove_empty_version_directory(versions)
        return sorted(current, key=lambda profile:profile["name"].casefold())


def _remove_profile_link(path):
    if os.name == "nt" and not path.is_symlink():
        path.rmdir()
    else:
        path.unlink()


def _remove_empty_version_directory(path):
    if all(entry.name == ".DS_Store" and entry.is_file() for entry in path.iterdir()):
        shutil.rmtree(path)


def configuration_id(choices, selection):
    if any(row["id"] == selection for row in choices):
        return selection
    matches = [row for row in choices if selection and selection in (row["name"], row.get("path"))]
    if len(matches) == 1:
        return matches[0]["id"]
    raise ResearchError("ambiguous_selection" if matches else "not_found", "请用可用方案的标识选择",
                        {"choices": matches or choices})


def project_preview(problem, configuration="", proposed_problem="", *, creation=None):
    problem = _text(problem, "原题", 200000)
    final_problem = _text(proposed_problem, "扩写题面", 200000) if proposed_problem else problem
    entries = catalog()
    choices = [{k: row[k] for k in ("id", "name", "path") if k in row}
               for row in entries["templates"] + entries["profiles"]]
    recommended = suggested_template(problem) or suggested_template(proposed_problem) or "research"
    ids = {row["id"] for row in choices}
    if configuration:
        configuration = configuration_id(choices, configuration)
    chosen = configuration or (recommended if recommended in ids else None)
    return {
        "runtime_defaults": profile_runtime_defaults(chosen, creation=creation) if chosen else None,
        "original_problem": problem,
        "problem": final_problem,
        "recommended": recommended if recommended in ids else None,
        "configuration": chosen,
        "choices": choices,
    }


def _accessible(key, scope):
    if scope is not None and isinstance(key, str) and key.startswith("path:"):
        raise ResearchError("unknown_template", "请从本机工作台访问发现目录")
    directory = template_directory(key)
    if is_user_template(key) and scope is not None:
        try:
            info = _library_info(directory)
        except ResearchError:
            raise ResearchError("unknown_template", "此工作台中没有该智能体配置") from None
        if info.get("owner") != scope:
            raise ResearchError("unknown_template", "此工作台中没有该智能体配置")
    return directory


def _source(base, scope=None, *, creation=None, apply_prompt_edits=True):
    with profile_layout_lock(is_user_template(base)):
        directory = _accessible(base, scope)
        files = split_sources({name:path.read_bytes() for name,path in config_paths(directory).items()})
    from .prompt_library import scheme_edits
    if apply_prompt_edits:
        files.update(scheme_edits(base, files))
    return _portable(files, creation=creation)


def profile_runtime_defaults(base, scope=None, *, creation=None):
    with profile_layout_lock(is_user_template(base)):
        directory = _accessible(base, scope)
        manifest = directory / "agents.yaml"
        if manifest.is_file():
            paths = [manifest]
            characters = directory / "characters"
            if characters.is_dir() and not characters.is_symlink():
                paths.extend(p for p in characters.iterdir() if p.suffix in (".yaml", ".yml"))
            files = _portable({p.relative_to(directory).as_posix():_catalog_bytes(p,_catalog_version(p)) for p in paths}, creation=creation)
        else:
            files = _source(base, scope, creation=creation)
    return runtime_summary(_read_yaml(files["agents.yaml"], "agents.yaml"))


def _portable(files, *, creation=None):
    files = dict(files)
    files.pop("project.yaml", None)
    creation_model = creation["runtime"]["model"] if creation else None
    bindings = {}
    agent = None
    if "agents.yaml" in files:
        agent = _read_yaml(files["agents.yaml"], "agents.yaml")
        if not isinstance(agent, dict) or not isinstance(agent.get("deployment"), dict):
            raise ResearchError("invalid_profile", "agents.yaml 缺少部署配置")
        dep = agent["deployment"]
        groups = dep.get("instance_groups")
        if not isinstance(groups, dict) or not all(isinstance(g,dict) for g in groups.values()):
            raise ResearchError("invalid_profile", "实例组格式无效")
        if creation:
            changes = dict(creation["runtime"])
            selected = runtime_summary(agent, include_groups=False)["executor"]
            if "executor" not in changes and selected != "host":
                changes["executor"] = plugin_model_route(agent.setdefault("executors", {}), selected, creation["client"])
            change_runtime(agent, changes)
            if creation_model == PLUGIN_MODELS["claude"]:
                # Claude CLI's highest effort is max; Pharos's Codex main uses ultra.
                for layer in (dep["defaults"], *dep["instance_groups"].values()):
                    if layer.get("reasoning_effort") == "ultra":
                        layer["reasoning_effort"] = "max"
        bindings = agent.get("executors", {})
        keep_portable_defaults(agent)
        for group in groups.values():
            for field in ("model", "executor"):
                group.pop(field, None)
        old = dep.pop("node_id", None)
        for key in ("node_profile", "state_directory"):
            dep.pop(key, None)
        network = dep.get("network", {})
        if isinstance(network, dict):
            for key in ("endpoint_key_ref", "join_info_file"):
                network.pop(key, None)
            if isinstance(network.get("iroh"), dict):
                network["iroh"].pop("bind_addr", None)
        rules = agent.get("project", {})
        if isinstance(rules, dict):
            if old and rules.get("master_node_id") == old:
                rules["master_node_id"] = "local"
            if isinstance(rules.get("network"), dict):
                dep["node_id"] = "local"
                if old and rules["network"].get("initial_node_id") == old:
                    rules["network"]["initial_node_id"] = "local"
    for path in files:
        if not path.startswith(("characters/", "flows/")) or not DOC_PATH.fullmatch(path):
            continue
        definition = _read_yaml(files[path], path)
        if not isinstance(definition, dict):
            raise ResearchError("invalid_profile", "角色或流程格式无效", {"path":path})
        owners = definition.get("steps", []) if path.startswith("flows/") else [definition]
        if not isinstance(owners,list) or not all(isinstance(owner,dict) for owner in owners):
            raise ResearchError("invalid_profile", "流程步骤格式无效", {"path":path})
        changed = False
        for owner in owners:
            if creation and agent is not None and owner.get("model_policy"):
                policy = agent.get("model_policies", {}).get(owner["model_policy"])
                if not isinstance(policy, dict) or not isinstance(policy.get("allowed_model_ids"), list):
                    raise ResearchError("invalid_profile", "角色引用了无效的模型准入策略", {"path":path})
                if creation_model not in policy["allowed_model_ids"]:
                    if creation_model != PLUGIN_MODELS[creation["client"]]:
                        raise ResearchError("model_forbidden", "指定型号不在此角色的模型准入名单中",
                                            {"path":path, "model":creation_model})
                    policy["allowed_model_ids"].append(creation_model)
            # A policy-pinned reviewer is independent of the scheme-wide model.
            if path.startswith("characters/") and owner.get("model_policy") and owner.get("model") not in (None, "", "YOUR_MODEL_ID"):
                route = owner.get("executor")
                if creation:
                    owner["model"] = creation_model
                    if "executor" in creation["runtime"]:
                        owner.pop("executor", None)
                        route = None
                    elif route:
                        route = owner["executor"] = plugin_model_route(bindings, route, creation["client"])
                    if creation_model == PLUGIN_MODELS["claude"] and owner.get("reasoning_effort") == "ultra":
                        owner["reasoning_effort"] = "max"
                    changed = True
                if route and isinstance(route,str) and agent is not None:
                    binding = portable_binding(bindings.get(route, {}))
                    if binding:
                        agent.setdefault("executors", {})[route] = binding
                    else:
                        del owner["executor"]
                        changed = True
                continue
            for field in ("model", "reasoning_effort", "executor"):
                if field in owner:
                    del owner[field]
                    changed = True
        if changed:
            files[path] = yaml_bytes(definition)
    if agent is not None:
        files["agents.yaml"] = yaml_bytes(agent)
    for path in LEGACY_PROBLEM_PATHS:
        # Some older roles still reference a task alias. resolve() supplies the new project's topic.
        if path in files:
            files[path] = b""
    return simplify_status_sources(files)


def _validate(root, files):
    try:
        _write_files(root, files)
    except (FileExistsError, IsADirectoryError, NotADirectoryError) as exc:
        raise ResearchError("invalid_profile", "配置中有文件与目录重名") from exc
    topic = root / "project.yaml"
    topic.write_bytes(NEUTRAL_TOPIC)
    try:
        return load_project(root)
    finally:
        topic.unlink()


def _writable(name):
    return name == "agents.yaml" or DOC_PATH.fullmatch(name) or (
        name.startswith("prompts/") and name.endswith(".md") and
        all(piece not in ("", ".", "..") for piece in name.split("/")) and "\\" not in name)


def _without_blank_names(path, value):
    """Omit optional display names left blank so they default to identifiers."""
    if not isinstance(value, dict):
        return value
    cleaned = dict(value)
    if isinstance(cleaned.get("name"), str) and not cleaned["name"].strip():
        cleaned.pop("name")
    if path.startswith("flows/") and isinstance(cleaned.get("steps"), list):
        steps = []
        for step in cleaned["steps"]:
            if isinstance(step, dict) and isinstance(step.get("name"), str) and not step["name"].strip():
                step = {key: item for key, item in step.items() if key != "name"}
            steps.append(step)
        cleaned["steps"] = steps
    return cleaned


def _asset_reader(config):
    for tool_id, spec in config.tools.items():
        if spec.get("implementation") == "cordate_tools:read_asset":
            return tool_id, None
    stem = "read_asset"
    index = 0
    while f"tools/{stem}.md" in config._files:
        index += 1
        stem = f"profile_asset_reader_{index}"
    return "custom." + stem, f"tools/{stem}.md"


def _draft_source(base, scope):
    with profile_layout_lock(is_user_template(base)):
        files = _source(base, scope)
        version = content_digest(files)
        revision = None
        if is_user_template(base):
            revision = _library_info(_accessible(base, scope)).get("revision")
            if revision:
                version = digest([revision, version])
        return files, version, revision


def prompt_previews(base, version, scope=None, *, role=None, flow=None, step=None, variant=None):
    from ..runtime.prompt_preview import saved_prompt

    files, current, _ = _draft_source(base, scope)
    if current != version:
        raise ResearchError("version_conflict", "已保存的方案版本已变化，请重新打开配置")
    with tempfile.TemporaryDirectory() as temp:
        config = _validate(Path(temp), files)
        if role is not None and (flow is not None or step is not None or role not in config.characters):
            raise ResearchError("invalid_profile", "请选择已保存的角色")
        if role is None and (flow not in config.flows or step not in {s["id"] for s in config.flows[flow]["steps"]}):
            raise ResearchError("invalid_profile", "请选择已保存的流程步骤")
        result = saved_prompt(config, role=role, flow=flow, step_id=step, variant=variant)
    return {"version": current, **result}


def source_view(base, scope=None):
    files, version, revision = _draft_source(base, scope)
    with tempfile.TemporaryDirectory() as temp:
        config = _validate(Path(temp),files)
    docs = {name:(config.read_text(name) if name.startswith("prompts/") else config.source_document(name))
            for name in files if _writable(name)}
    preset_path = "characters/permission-limits.json"
    uses_presets = any(path.startswith("characters/") and isinstance(doc,dict) and
                       doc.get("permission_limits") == preset_path for path, doc in docs.items())
    presets = _read_yaml(files[preset_path], preset_path) if uses_presets else {}
    # The editor can only save authored material documents. Generated materials
    # (for example a compiled workflow's ticket material) stay derived and are
    # never written back as role switches.
    authored_states = {
        Path(name).stem: config.states[Path(name).stem]
        for name in files
        if name.startswith("states/") and DOC_PATH.fullmatch(name)
        and Path(name).stem in config.states
    }
    return {"version":version, **({"save_request_id":revision} if revision else {}),
            "documents":docs, "preset_limits":presets,
            "runtime_defaults":runtime_summary(config.source_document("agents.yaml")),
            "permissions":{key:material_switches(role["permissions"],authored_states)
                           for key,role in config.characters.items()},
            "write_actions":{key:{mat:grant.get("actions", []) for mat,grant in role["permissions"].get("write",{}).items()
                                  if mat in authored_states}
                             for key,role in config.characters.items()},
            "tools":sorted(set(config.tools) | STATE_TOOLS |
                           (TASK_TOOLS | TASK_MANAGE_TOOLS | CLAIM_TOOLS
                            if (config.triggers or config.tasks) else set()) | WORKSPACE_TOOLS |
                           (AGENT_TOOLS if config.states.get("user_messages", {}).get("scope") == "node_private" else set()) |
                           (SHARED_TOOLS if any(s["kind"] in FILE_MATERIAL_KINDS for s in config.states.values()) else set())),
            "asset_reader":_asset_reader(config)[0],
            "assets":[k for k in files if k.startswith("assets/")]}


def _existing(key, signature):
    with profile_layout_lock():
        path = saved_profile_directory(key)
        if path is None:
            return None
        info = _library_info(path)
        if info.get("request") != signature:
            raise ResearchError("version_conflict", "该创建请求已经保存了另一份内容")
        return _dated_profile(info)


def save(data, scope=None, owner=None):
    key = _request_key(data)
    name = _text(data.get("name"), "智能体配置名称", 120)
    with profile_layout_lock():
        organize_profile_folders()
        signature = digest([owner,data])
        existing = _existing(key, signature)
        if existing:
            return existing
        return _install(draft_files(data, scope, publishing=True), key, name, signature, owner)


def save_revision(base, data, scope=None):
    if not is_user_template(base) or data.get("base") != base:
        raise ResearchError("invalid_profile", "只能更新已载入的个人配置")
    with profile_layout_lock():
        organize_profile_folders()
        directory = _accessible(base, scope)
        previous = _library_info(directory)
        owner = previous.get("owner")
        key = _request_key(data)
        name = _text(data.get("name"), "智能体配置名称", 120)
        signature = digest(["revision", owner, data])
        if previous.get("revision") == key:
            if previous.get("revision_request") != signature:
                raise ResearchError("version_conflict", "该保存请求已有另一份内容")
            return _dated_profile(previous)
        return _install(draft_files(data, scope, publishing=True), base[5:], name, previous.get("request"), owner,
                        previous=directory, revision=(key, signature, _dated_profile(previous)["created_at"]))


def save_editor(data, scope, owner, *, base=None):
    """Return the exact saved revision so the open editor can continue editing."""
    with profile_layout_lock():
        saved = save_revision(base, data, scope) if base else save(data, scope, owner)
        if not data.get("return_source"):
            return saved
        return {**saved, "source": source_view(saved["id"], scope)}


def yaml_draft(data, scope):
    """Preview the native files which the form draft would save."""
    files = draft_files({**data, "renames": {}}, scope)
    return {path: contents.decode("utf-8") for path, contents in files.items() if _writable(path)}


def delete(key, updated_at, scope=None):
    if not is_user_template(key):
        raise ResearchError("unknown_template", "请选择已保存的智能体配置")
    with profile_layout_lock():
        organize_profile_folders()
        directory = _accessible(key, scope)
        if _library_info(directory)["profile"]["updated_at"] != updated_at:
            raise ResearchError("version_conflict", "配置已更新，请刷新列表后再删除。")
        with tempfile.TemporaryDirectory(dir=directory.parent.parent, prefix=".deleted-agent-profile-") as temporary:
            directory.rename(Path(temporary) / directory.name)
    return {"deleted":True}


def draft_files(data, scope, *, publishing=False):
    """Apply the studio draft to an authorized and version-checked source."""
    files, version, _ = _draft_source(data.get("base"), scope)
    if version != data.get("base_version"):
        raise ResearchError("version_conflict", "起始智能体配置已更新，请重新载入后创建")
    attachments = data.get("attachments", {})
    if not isinstance(attachments, dict):
        raise ResearchError("invalid_profile", "资料文件格式有误")
    if attachments:
        with tempfile.TemporaryDirectory() as temp:
            original = _validate(Path(temp), files)
        reader, path = _asset_reader(original)
        if path:
            files[path] = ASSET_READER.read_bytes().replace(b"id: custom.read_asset", b"id: " + reader.encode(), 1)
    for path, encoded in attachments.items():
        if not path.startswith("assets/") or path in files:
            raise ResearchError("invalid_profile", "请选择未被占用的资料文件名", {"path":path})
        try:
            files[path] = base64.b64decode(encoded, validate=True)
        except (TypeError, ValueError, binascii.Error) as exc:
            raise ResearchError("invalid_profile", "附件内容无效", {"path":path}) from exc
    renames = copy.deepcopy(data.get("renames") or {})
    if not isinstance(renames, dict):
        raise ResearchError("invalid_profile", "改名内容须按对象类型提供")
    changes = data.get("documents", {})
    if not isinstance(changes, dict):
        raise ResearchError("invalid_profile", "配置文件内容无效")
    for path, value in changes.items():
        if not _writable(path):
            raise ResearchError("invalid_profile", "请选择角色、材料、流程或提示词文件")
        if publishing and not data.get("preserve_labels") and DOC_PATH.fullmatch(path) and isinstance(value, dict):
            # API clients may supply the desired name on a new or edited document.
            # Existing labels in an untouched imported template are historical metadata.
            p = Path(path)
            old = _read_yaml(files[path], path) if path in files else {}
            def requested(target, key, new_label, old_label):
                if new_label and new_label != old_label and new_label != key:
                    if not isinstance(target, dict) or target.get(key,new_label) != new_label:
                        raise ResearchError("invalid_profile", "同一对象提供了两个不同的名称", {"path":path})
                    target[key] = new_label
            local_mailbox = (
                p.parts[0] == "states" and p.stem == "user_messages"
                and value.get("kind") == "list" and value.get("scope") == "node_private"
            )
            if not local_mailbox:
                requested(renames.setdefault(p.parts[0],{}),p.stem,value.get("name"),old.get("name"))
            if p.parts[0] == "flows" and isinstance(value.get("steps"), list):
                old_steps = {st["id"]:st.get("name") for st in old.get("steps", ())}
                for st in value["steps"]:
                    if isinstance(st,dict) and isinstance(st.get("id"),str):
                        requested(renames.setdefault("steps",{}).setdefault(p.stem,{}),
                                  st["id"],st.get("name"),old_steps.get(st["id"]))
        if value is None and path != "agents.yaml":
            files.pop(path, None)
        elif path.startswith("prompts/") and isinstance(value, str):
            files[path] = value.encode()
        elif not path.startswith("prompts/") and isinstance(value, dict):
            files[path] = yaml_bytes(_without_blank_names(path, value))
        else:
            raise ResearchError("invalid_profile", "文件内容格式有误", {"path":path})
    switches = data.get("permissions", {})
    if not isinstance(switches,dict):
        raise ResearchError("invalid_profile", "材料权限格式有误")
    if switches:
        states = {Path(k).stem for k in files if k.startswith("states/") and DOC_PATH.fullmatch(k)}
        roles = {Path(k).stem:k for k in files if k.startswith("characters/") and DOC_PATH.fullmatch(k)}
        for role, bits in switches.items():
            if role not in roles:
                raise ResearchError("invalid_profile","权限引用了未知角色")
            path = roles[role]
            doc = _read_yaml(files[path], path)
            set_material_switches(doc, bits, states)
            files[path] = yaml_bytes(doc)
    return rename_scheme(files, renames, preserve_labels=bool(data.get("preserve_labels")))


def _install(files, key, name, signature, owner, *, previous=None, revision=None):
    library = profile_library()
    with profile_layout_lock(), tempfile.TemporaryDirectory(dir=library, prefix=".new-profile-") as temp:
        if previous is None:
            organize_profile_folders()
            existing = _existing(key, signature)
            if existing:
                return existing
        folder = _folder_name(name)
        staged = Path(temp) / folder
        staged.mkdir(mode=0o700)
        portable = _portable(files)
        manifest = _read_yaml(portable["agents.yaml"], "agents.yaml")
        manifest["name"] = name
        portable["agents.yaml"] = yaml_bytes(manifest)
        config = _validate(staged, portable)
        from ..scaffold import needs_model_binding
        saved_at = utc_now()
        info = {"id":"user:"+key,"name":name,"roles":len(config.characters),"materials":len(config.states),
                "flows":len(config.flows),"triggers":len(config.raw.get("triggers", {})),
                "groups":len(config.groups),"needs_model":needs_model_binding(config),
                "created_at":revision[2] if revision else saved_at, "updated_at":saved_at}
        metadata = {"request":signature, "owner":owner, "profile":info}
        if revision:
            metadata["revision"], metadata["revision_request"] = revision[:2]
        (staged / METADATA).write_text(json.dumps(metadata, ensure_ascii=False))
        destination = _folder_destination(library, folder, previous)
        replace_profile_directory(staged, destination, previous)
    return info


def import_archive(key, name, contents, owner=None):
    key = _request_key({"request_id":key})
    name = _text(name, "智能体配置名称", 120)
    signature = digest([owner,name,digest(contents)])
    existing = _existing(key, signature)
    if existing:
        return existing
    files = {}
    try:
        with zipfile.ZipFile(io.BytesIO(contents)) as bundle:
            entries = []
            for item in bundle.infolist():
                parts = PurePosixPath(item.filename).parts
                if (item.is_dir() or "__MACOSX" in parts or
                        any(p == ".DS_Store" or p.startswith("._") for p in parts)):
                    continue
                entries.append(item)
            names = [PurePosixPath(item.filename) for item in entries]
            nested = (names and all(len(p.parts)>1 and p.parts[0]==names[0].parts[0] for p in names)
                      and any(p.parts[1:] == ("agents.yaml",) for p in names))
            if sum(item.file_size for item in entries) > 64 * 1024 * 1024:
                raise ResearchError("publication_size", "智能体配置解压后超过 64 MiB")
            seen = set()
            for item, path in zip(entries, names):
                if (path.is_absolute() or ".." in path.parts or not path.parts or str(path) != item.filename
                        or "\\" in item.filename or stat.S_ISLNK(item.external_attr >> 16)):
                    raise ResearchError("publication_path", "压缩包中有不安全的文件路径")
                key_path = PurePosixPath(*path.parts[1:]) if nested else path
                if (key_path.as_posix() not in ("agents.yaml", "project.yaml") and
                        key_path.parts[0] not in ("characters","states","flows","prompts","assets","tools")):
                    raise ResearchError("publication_path", "请导入仅含智能体配置的 ZIP", {"path":str(key_path)})
                if item.file_size > MAX_FILE_BYTES or str(key_path).casefold() in seen:
                    raise ResearchError("publication_size", "文件过大或文件名重复", {"path":str(key_path)})
                seen.add(str(key_path).casefold())
                files[str(key_path)] = bundle.read(item)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise ResearchError("invalid_profile", "无法读取此 ZIP，请使用未加密的标准压缩包") from exc
    if "agents.yaml" not in files:
        raise ResearchError("invalid_profile", "压缩包缺少 agents.yaml")
    return _install(files, key, name, signature, owner)


def archive(key, scope=None):
    if not is_user_template(key):
        raise ResearchError("unknown_template", "请选择已保存的智能体配置")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream,"w",zipfile.ZIP_DEFLATED) as result:
        for name, data in _source(key, scope).items():
            result.writestr(name, data)
    return stream.getvalue()


def create_task(key, data, scope=None, *, workspace=False, parent=None, node_profile=None, participation=None, creation=None):
    from ..scaffold import initialize_project

    if not isinstance(key,str) or not key or (not workspace and not is_user_template(key)):
        raise ResearchError("unknown_template", "请选择已保存的智能体配置")
    if scope is not None:
        _accessible(key, scope)
    token = _request_key(data)
    problem = _text(data.get("problem"), "研究题目", 200000)
    name = _text(data.get("name") or (problem.splitlines()[0][:80] if workspace else None), "课题名称", 160)
    if "output_language" in data:
        validate_output_language(data["output_language"], "output_language")
    model = data.get("model")
    if model is not None:
        model = _text(model, "模型", 256)
    if parent is None:
        from .workbench import preferences
        selected=preferences().get("project_home")
        if selected and not Path(selected).is_dir():
            raise ResearchError("project_location","项目默认保存位置已离线")
        parent=Path(selected) if selected else profile_library().parent / "projects"
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    project_id = "project-" + token
    destination = parent / project_id
    if participation is None:
        participation = "network" if workspace else "single_node"
    # Keep pre-existing network requests replayable and distinguish new local projects.
    signature_parts = [key, data, "workspace"] if workspace else [key, data]
    if workspace and participation == "single_node":
        signature_parts.append(participation)
    if creation:
        signature_parts.append(creation)
    signature = digest(signature_parts)
    def result():
        marker = destination / ".cordate" / "profile-creation.json"
        try:
            matched = marker.is_file() and json.loads(marker.read_text(encoding="utf-8")) == signature
        except (OSError, ValueError, RecursionError):
            matched = False
        if not matched:
            raise ResearchError("version_conflict", "课题目录已被其他创建请求使用")
        return {"id":project_id,"name":name,"directory":str(destination),"template":key}

    if destination.exists():
        return result()
    with tempfile.TemporaryDirectory(dir=parent) as temporary:
        staged = Path(temporary) / "project"
        initialize_project(staged,template=key,project_id=project_id,project_name=name,problem=problem,
                           output_language=data.get("output_language"),model=model,
                           participation=participation,use_config_defaults=workspace or model is None,
                           idle=workspace or model is None,node_profile=node_profile,creation=creation)
        marker = staged / ".cordate"
        marker.mkdir(exist_ok=True)
        (marker/"profile-creation.json").write_text(json.dumps(signature))
        try:
            staged.rename(destination)
        except OSError:
            if not destination.exists():
                raise
    return result()
