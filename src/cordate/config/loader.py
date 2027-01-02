"""Strict seven-category project loading and immutable effective configuration."""

from __future__ import annotations

import copy
import hashlib
import json
from functools import lru_cache
import os
import math
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from cordate.errors import ResearchError
from cordate.loop_schedule import DAILY_TIME
from cordate.util import digest
from .sources import config_paths, content_digest, open_config_reference, local_directory, workspace_root
from .schema import check_json, validate_json_schema
from .workflow import compile_workflow, grant_workflow_permissions
from .tasks import compile_tasks, grant_task_permissions
from cordate import shared_workspace

STATE_TOOLS = frozenset(
    {
        "state.describe",
        "state.get",
        "state.query",
        "state.append",
        "state.update",
        "state.board",
        "state.propose",
        "state.set_status",
        "state.invalidate",
        "state.replace",
        "state.export",
    }
)
TASK_TOOLS = frozenset({"task.delegate", "task.reply", "task.discuss"})
TASK_MANAGE_TOOLS = frozenset({"task.set_priority", "task.resume", "task.cancel"})
CLAIM_TOOLS = frozenset({"task.available", "task.claim"})
AGENT_TOOLS = frozenset({"agent.send", "agent.peers"})
WORKSPACE_TOOLS = frozenset({"workspace.list", "workspace.read", "workspace.write"})
SHARED_TOOLS = frozenset({"shared.read", "shared.write"})
FILE_MATERIAL_KINDS = frozenset({"folder", "other"})
ACTIONS = frozenset({"append", "set_status", "replace", "invalidate"})
BOARD_ACTIONS = frozenset({"start_topic","reply","reply_assigned","edit_own","manage_topics"})


def expanded_actions(actions):
    effective = set(actions)
    if "append" in effective:
        effective.update(("start_topic","reply"))
    if "reply" in effective:
        effective.add("reply_assigned")
    return effective


COMMON_ROLE_FIELDS = frozenset(
    {
        "id",
        "permissions",
        "permission_limits",
        "private_states",
        "model_policy",
        "placement",
        "task_completion",
        "required_tools",
        "project_concurrency_limit",
        "tools",
        "capabilities",
    }
)
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
SCHEME_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
FIELD_NAME = re.compile(r"[^\W_][\w.-]{0,127}")
MAX_FILE_BYTES = 8 * 1024 * 1024
CORE_FIELDS = frozenset(
    {
        "id",
        "record_type",
        "record_state",
        "proposal_revision",
        "author",
        "created_at",
        "updated_at",
        "updated_by",
        "status",
        "domain",
        "replacement_ref",
        "replaces",
        "relation",
        "thread_ref",
        "reply_to",
        "topic_title",
        "topic_status",
        "board_version",
        "board_removed",
        "board_event",
        "board_anchor",
        "content_ref",
        "category",
        "status_note",
    }
)


class FrozenDict(dict):
    def _immutable(self, *args, **kwargs):
        raise TypeError("Configuration snapshots are immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = (
        __ior__
    ) = _immutable

    def __deepcopy__(self, memo):
        return {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}

    def __reduce__(self):
        return (FrozenDict, (dict(self),))


class FrozenList(list):
    def _immutable(self, *args, **kwargs):
        raise TypeError("Configuration snapshots are immutable")

    __setitem__ = __delitem__ = append = clear = extend = insert = pop = remove = (
        reverse
    ) = sort = __iadd__ = __imul__ = _immutable

    def __deepcopy__(self, memo):
        return [copy.deepcopy(v, memo) for v in self]

    def __reduce__(self):
        return (FrozenList, (list(self),))


def freeze(value):
    if isinstance(value, dict):
        return FrozenDict({k: freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return FrozenList(freeze(v) for v in value)
    return value


class UniqueLoader(yaml.SafeLoader):
    pass


def _unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise ResearchError("config_key", "YAML mapping keys must be strings")
        if key in result:
            raise ResearchError("duplicate_key", "Duplicate YAML key", {"key": key})
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping
)


def _error(message, path, code="config_invalid"):
    raise ResearchError(code, message, {"path": path})


def _object(value, allowed, path, required=()):
    if not isinstance(value, dict):
        _error("Expected an object", path)
    unknown = set(value) - set(allowed)
    if unknown:
        _error("Unknown fields: " + ", ".join(sorted(unknown)), path, "unknown_field")
    missing = set(required) - set(value)
    if missing:
        _error("Missing fields: " + ", ".join(sorted(missing)), path)
    return value


def _strings(value, path, *, unique=True):
    if not isinstance(value, list) or any(
        not isinstance(x, str) or not x for x in value
    ):
        _error("Expected a list of nonempty strings", path)
    if unique and len(set(value)) != len(value):
        _error("Duplicate list item", path)
    return value


def _capabilities(value, path):
    """Validate capability labels without rewriting the authored list."""
    if not isinstance(value, list):
        _error("Expected a list of capability labels", path)
    seen = set()
    for item in value:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > 64
            or not item.isprintable()
            or not item.strip()
            or item != item.strip()
        ):
            _error(
                "Each capability must be a nonempty printable string of at most 64 characters",
                path,
            )
        if item in seen:
            _error("Duplicate capability label", path)
        seen.add(item)
    return value


def validate_node_profile(profile):
    path = "deployment.node_profile"
    _object(profile, {"display_name", "owner_name", "owner_email", "owner_phone", "owner_wechat", "description"}, path)
    for key, value in profile.items():
        limit = {"owner_email":254, "description":512}.get(key, 128)
        if not isinstance(value, str) or not 0 < len(value) <= limit or not value.isprintable() or not value.strip():
            _error("Expected nonempty, bounded text", path + "." + key)
        if key=="owner_phone" and (not re.fullmatch(r"[+0-9() .-]+",value) or not 5<=sum(c.isdigit() for c in value)<=20):
            _error("Expected a contact telephone number",path+"."+key)
        if key == "owner_email" and not re.fullmatch(r"[^@\s]+@[^@\s]+", value):
            _error("Expected a contact email address", path + "." + key)
    return dict(profile)


def _id(value, path):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        _error("Invalid stable identifier", path)
    return value


def scheme_name(value, path):
    if not isinstance(value, str) or not SCHEME_NAME.fullmatch(value):
        _error("标识须以英文字母或数字开头，只可包含英文字母、数字、下划线、点和短横线，最长 128 个字符", path)
    return value


def domain_field_name(value, path):
    if not isinstance(value, str) or not FIELD_NAME.fullmatch(value):
        _error("字段名须以文字或数字开头，只可包含文字、数字、下划线、点和短横线，最长 128 个字符", path)
    return value


def _choice(value, choices, path):
    if not isinstance(value, str) or value not in choices:
        _error("Unsupported value", path)
    return value


def group_enabled(group):
    """Zero disables a group. A null trigger capacity serves pending events on demand."""
    return group["count" if "count" in group else "max_concurrent"] != 0


def _count(value, path, minimum=0, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not int or value < minimum:
        _error("Expected a bounded integer", path)


def _bool(value, path):
    if type(value) is not bool:
        _error("Expected boolean", path)


def _validate_reference_where(rule, states, path):
    if not isinstance(rule, dict) or not rule:
        _error("Reference conditions must be a nonempty mapping", path)
    alternatives = [rule]
    if "any_of" in rule:
        alternatives = rule["any_of"]
        if set(rule) != {"any_of"} or not isinstance(alternatives, list) or not alternatives:
            _error("any_of requires a nonempty list of alternative reference conditions", path)
    for conditions in alternatives:
        if not isinstance(conditions, dict) or not conditions:
            _error("Each reference alternative must be a nonempty mapping", path)
        material = conditions.get("material")
        if "material" in conditions and (not isinstance(material, str) or material not in states):
            _error("Reference condition names an unknown material", path)
        target = states.get(material, {})
        for key, value in conditions.items():
            if key == "material":
                continue
            if key == "record_state":
                _choice(value, {"active", "void"}, path)
            elif key == "record_type":
                _choice(value, {"node", "edge", "item", "file", "message", "document"}, path)
            elif key == "author.role_id":
                roles = value if isinstance(value, list) else [value]
                if not roles or any(not isinstance(role, str) or not role for role in roles):
                    _error("Reference authors require one or more role identifiers", path)
            elif key == "status":
                values = value if isinstance(value, list) else [value]
                if (not values or any(not isinstance(v, str) or not v for v in values)
                        or len(values) != len(set(values))):
                    _error("Reference statuses must be distinct nonempty strings", path)
                if target and any(v not in target.get("status_values", ()) for v in values):
                    _error("Reference condition names an unknown target status", path)
            elif isinstance(key, str) and key.startswith("domain.") and key.count(".") == 1:
                field = target.get("domain_fields", {}).get(key[7:], {})
                kind = field.get("type") if isinstance(field, dict) else None
                allowed = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,)}
                if type(value) not in allowed.get(kind, ()) or (type(value) is float and not math.isfinite(value)):
                    _error("Domain reference conditions require a named material and a matching scalar field", path)
            else:
                _error("Unknown reference condition", path)


def business_path(schema, path, reserved=()):
    """Bare authored names are accepted alongside existing exact field paths."""
    if isinstance(path, str):
        head = path.partition(".")[0]
        if head not in CORE_FIELDS and head not in reserved and head in schema.get("domain_fields", {}):
            return "domain." + path
    return path


def feedback_test(value):
    if isinstance(value, dict):
        key, expected = next(iter(value.items()))
        return "domain." + key.removeprefix("domain."), expected
    return "status", value


def completion_values(rule, schema):
    if "field" in rule:
        return schema.get("domain_fields", {}).get(rule["field"], {}).get("enum", ())
    return schema.get("status_values", ())


def handoff_outcomes(states, rule):
    result = rule.get("result")
    if result == "review":
        schema = states[rule["material"]]
        return (schema["initial_status"], *schema["proposal"]["returned"])
    return tuple(result or ())


def _field_path(value, state, path):
    if (
        not isinstance(value, str)
        or not value
        or any(not part for part in value.split("."))
    ):
        _error("Invalid state field path", path)
    root = value.split(".")[0]
    if root not in CORE_FIELDS or (
        root == "domain"
        and "." in value
        and value.split(".")[1] not in state["domain_fields"]
    ):
        _error("Unknown state field path", path)


def _limits(value, path):
    _object(value, {"round", "flow"}, path)
    for scope, conf in value.items():
        _object(
            conf,
            {"token_limit", "execution_time_limit"}
            | ({"on_limit"} if scope == "round" else set()),
            path + "." + scope,
        )
        if "token_limit" in conf:
            _count(conf["token_limit"], path + ".token_limit", nullable=True)
        if "execution_time_limit" in conf:
            num = conf["execution_time_limit"]
            if num is not None and (
                type(num) not in (int, float) or not math.isfinite(num) or num < 0
            ):
                _error("Execution time must be finite and nonnegative", path)
        if "on_limit" in conf:
            _choice(
                conf["on_limit"],
                {"new_session", "resume_session", "continue_goal", "next_step"},
                path + ".on_limit",
            )


def _reasoning_effort(conf, path):
    if "reasoning_effort" in conf:
        effort = conf["reasoning_effort"]
        if not isinstance(effort, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", effort):
            _error("Expected a backend reasoning effort identifier", path + ".reasoning_effort")


def _goal_duration(value, path, *, group_parameter=False):
    if "goal_duration_seconds" in value:
        mode = value.get("mode", "flow" if "flow" in value else None)
        if mode != "goal" and not (group_parameter and mode is None):
            _error("Goal duration requires goal mode", path + ".goal_duration_seconds")
        _count(value["goal_duration_seconds"], path + ".goal_duration_seconds", 1)


def _loop_daily_at(value, path):
    if value is None:
        return
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list):
        _error("每日定时须使用 24 小时制 HH:MM", path)
    normalized = []
    for item in values:
        if not isinstance(item, str) or not DAILY_TIME.fullmatch(item):
            _error("每日定时须使用 24 小时制 HH:MM", path)
        if item in normalized:
            _error("每日定时不能有重复时间", path)
        normalized.append(item)


def _loop_timezone(value, path):
    if value is None:
        return
    if not isinstance(value, str) or not value.strip():
        _error("未知的时区", path)
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        _error("未知的时区", path)


def _execution(value, path, *, group_parameters=False):
    _object(
        value,
        {"mode", "flow", "loop", "session", "goal_duration_seconds", "environment"},
        path,
    )
    if "environment" in value:
        _choice(value["environment"], {"isolated", "host"}, path + ".environment")
    _goal_duration(value, path, group_parameter=group_parameters)
    if "flow" in value:
        if "mode" in value and value["mode"] != "flow":
            _error("A flow reference cannot use a different execution mode", path)
        value.setdefault("mode", "flow")
    if "mode" in value:
        _choice(value["mode"], {"single_round", "goal", "flow"}, path + ".mode")
    if "loop" in value:
        _object(
            value["loop"],
            {"max_cycles", "interval_seconds", "daily_at", "timezone"},
            path + ".loop",
        )
        if "max_cycles" in value["loop"]:
            _count(value["loop"]["max_cycles"], path + ".max_cycles", 1, True)
        if "interval_seconds" in value["loop"]:
            interval = value["loop"]["interval_seconds"]
            if interval is not None and (type(interval) is not int or interval < 0):
                _error("循环间隔必须是非负整数秒", path + ".interval_seconds")
            if interval is not None and interval > 2**31 - 1:
                _error("循环间隔超出可支持的范围", path + ".interval_seconds")
        if "daily_at" in value["loop"]:
            _loop_daily_at(value["loop"]["daily_at"], path + ".daily_at")
        if "timezone" in value["loop"]:
            _loop_timezone(value["loop"]["timezone"], path + ".timezone")
    if "session" in value:
        _session(value["session"], path + ".session", None)


def _session(value, path, previous):
    _object(value, {"action", "step"}, path, {"action"})
    _choice(value["action"], {"new", "resume"}, path + ".action")
    if value["action"] == "new" and "step" in value:
        _error("New session cannot reference a previous step", path)
    if (
        value["action"] == "resume"
        and previous is not None
        and value.get("step") not in previous
    ):
        _error("Session resume must reference a preceding step in this flow", path)
    if previous is None and "step" in value:
        _error("A non-flow session cannot name a flow step", path)


def _transitions(value, state, path, *, check_source=True):
    if not isinstance(value, list):
        _error("Expected transition list", path)
    allowed = set(state.get("status_values", ()))
    for item in value:
        _object(item, {"from", "to"}, path, {"from", "to"})
        _strings(item["from"], path + ".from")
        if (check_source and not set(item["from"]).issubset(allowed)) or item["to"] not in allowed:
            _error("Transition contains unknown status", path)


def uses_status_transitions(schema):
    return schema.get("kind") == "project_goal" or bool(schema.get("proposal"))


def writable_statuses(grant):
    """Old execution grants and saved schemes can contain a from/to list."""
    if "statuses" in grant:
        return grant["statuses"]
    if "transitions" in grant:
        return list(dict.fromkeys(edge["to"] for edge in grant["transitions"] if edge["from"]))
    return None


def _simple_permissions(value, states):
    if not isinstance(value, dict) or not value or not set(value) <= set(states):
        return False
    return not set(value) <= {"read", "write", "propose"} or all(
        isinstance(row, dict) and set(row) <= {"read", "write", "propose"}
        and all(type(enabled) is bool for enabled in row.values())
        for row in value.values()
    )


def material_switches(permissions, states):
    """The independent material grants exposed by the editor."""
    return {
        material: {side: material in permissions.get(side, {}) for side in (("read", "write", "propose") if states[material].get("proposal") else ("read", "write"))}
        for material in states
    }


def set_material_switches(document, switches, states):
    """Keep a legacy role's constraints across an off/on round trip."""
    _object(switches, set(states), "permissions")
    for material, row in switches.items():
        _object(row, {"read", "write", "propose"}, "permissions." + material)
        for name, enabled in row.items():
            _bool(enabled, "permissions." + material + "." + name)
    old = document.get("permissions", {})
    if old and not _simple_permissions(old, states):
        document["permission_limits"] = old
    document["permissions"] = {
        material: {k: v for k, v in row.items() if v}
        for material, row in switches.items() if any(row.values())
    }


def validate_permissions(value, states, path="permissions", role=None, limits=None):
    if _simple_permissions(value, states):
        expanded = {}
        if limits is not None:
            validate_permissions(limits, states, path + ".limits")
        for material, row in value.items():
            _object(row, {"read", "write", "propose"}, path + "." + material)
            for category, enabled in row.items():
                _bool(enabled, path + "." + material + "." + category)
                if enabled:
                    default = {"read": {"allow_export": True}, "write": {"actions": sorted(ACTIONS)}, "propose": {}}[category]
                    if role is not None:
                        default = role.get(category, {}).get(material, default)
                    grant = (limits or {}).get(category, {}).get(material, default)
                    expanded.setdefault(category, {})[material] = copy.deepcopy(grant)
        value = expanded
    elif limits is not None:
        # An empty matrix disables every grant, but keeps template boundaries
        # for when the operator later re-enables a permission.
        if value:
            _error("permission_limits requires a per-material read/write matrix", path)
        validate_permissions(limits, states, path + ".limits")
    _object(value, {"read", "write", "propose"}, path)
    for category, materials in value.items():
        if not isinstance(materials, dict):
            _error("Permission category must map materials", path)
        for material, grant in materials.items():
            if material not in states:
                _error("Unknown permission material", path + "." + material)
            if category == "propose" and not states[material].get("proposal"):
                _error("Proposal permission requires a material proposal workflow", path + "." + material)
            allowed_keys = (
                {"records", "fields", "allow_export"}
                if category == "read"
                else {"records", "fields"} if category == "propose" else {"records", "fields", "actions", "transitions", "statuses"}
            )
            _object(
                grant,
                allowed_keys,
                path + "." + material,
                {"actions"} if category == "write" else (),
            )
            if "records" in grant:
                _choice(
                    grant["records"],
                    {"all", "own_authored", "own_or_bound", "bound_record", "subject"},
                    path + ".records",
                )
            if "fields" in grant:
                _strings(grant["fields"], path + ".fields")
                for name in grant["fields"]:
                    _field_path(name, states[material], path + ".fields." + name)
            if "allow_export" in grant:
                _bool(grant["allow_export"], path + ".allow_export")
            if category == "write":
                _strings(grant["actions"], path + ".actions")
                if BOARD_ACTIONS.intersection(grant["actions"]) and {"append","replace","invalidate"}.intersection(grant["actions"]):
                    _error("Use explicit board actions together or legacy record actions separately",path)
                allowed_actions = ACTIONS
                if states[material]["kind"] == "message_board":
                    allowed_actions = allowed_actions | BOARD_ACTIONS
                if states[material]["kind"] == "list" and not states[material].get("proposal"):
                    allowed_actions = allowed_actions | {"update"}
                if not set(grant["actions"]).issubset(allowed_actions):
                    _error("Unknown state action", path)
            schema = states[material]
            if "statuses" in grant:
                if "transitions" in grant:
                    _error("同一权限只需声明可写结果或专用流程转换中的一项", path)
                _strings(grant["statuses"], path + ".statuses")
                if not set(grant["statuses"]).issubset(schema.get("status_values", ())):
                    _error("可写状态包含材料未声明的值", path)
            if "transitions" in grant:
                _transitions(grant["transitions"], schema, path + ".transitions", check_source=uses_status_transitions(schema))
                if uses_status_transitions(schema):
                    actual = {(a, t["to"]) for t in grant["transitions"] for a in t["from"]}
                    allowed = {(a, t["to"]) for t in schema.get("status_transitions", ()) for a in t["from"]}
                    if not actual.issubset(allowed):
                        _error("Grant exceeds material transitions", path)
                else:
                    # Do not mutate a caller's source document or a pinned grant.
                    grant = {**grant, "statuses": writable_statuses(grant)}
                    del grant["transitions"]
                    value = {**value, category: {**value[category], material: grant}}
            if role is not None:
                parent = role.get(category, {}).get(material)
                if parent is None:
                    _error(
                        "Restriction adds an ungranted material",
                        path,
                        "permission_escalation",
                    )
                if category == "write" and not expanded_actions(grant["actions"]).issubset(expanded_actions(parent.get("actions", ()))):
                    _error(
                        "Restriction adds an ungranted action",
                        path,
                        "permission_escalation",
                    )
                if grant.get("allow_export") and not parent.get("allow_export", False):
                    _error(
                        "Restriction adds export permission",
                        path,
                        "permission_escalation",
                    )
                if (
                    "fields" in parent
                    and "fields" in grant
                    and any(
                        not any(
                            field == upper or field.startswith(upper + ".")
                            for upper in parent["fields"]
                        )
                        for field in grant["fields"]
                    )
                ):
                    _error(
                        "Restriction adds an ungranted field",
                        path,
                        "permission_escalation",
                    )
    return value


def _tools_selection(value, catalog, path):
    if value == "all":
        return set(catalog)
    _strings(value, path)
    if not set(value).issubset(catalog):
        _error("Unknown tool ID", path)
    return set(value)


def _read_yaml(content, path):
    try:
        result = yaml.load(content, Loader=UniqueLoader)
        check_json(result)
        return result
    except ResearchError:
        raise
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        raise ResearchError(
            "config_yaml", "Invalid YAML", {"path": path, "reason": str(exc)}
        ) from exc


@lru_cache(maxsize=1)
def _legacy_instruction_digests():
    return json.loads(Path(__file__).with_name("legacy_instruction_assets.json").read_text(encoding="utf-8"))


LEGACY_PROBLEM_PATHS = ("assets/project/PROBLEM.md", "assets/native/task.md", "assets/problem.md")
OUTPUT_LANGUAGES = ("en", "zh-CN")


def validate_output_language(value, path="project.yaml.output_language"):
    if value not in OUTPUT_LANGUAGES:
        _error("科研产出语言须为 en 或 zh-CN", path, "invalid_output_language")


class TopicDumper(yaml.SafeDumper):
    """Render multiline task text literally so equations and paragraphs remain readable."""


def _topic_string(dumper, value):
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


TopicDumper.add_representer(str, _topic_string)


def yaml_bytes(value):
    return yaml.dump(value, Dumper=TopicDumper, allow_unicode=True, sort_keys=False).encode("utf-8")


def split_manifest(raw, files):
    """Adapt an old combined document without changing a signed source directory."""
    agent = copy.deepcopy(raw)
    project = agent["project"]
    topic = {key: project.pop(key) for key in ("id", "name") if key in project}
    for path in LEGACY_PROBLEM_PATHS:
        if path in files:
            topic["problem"] = files[path].decode("utf-8")
            break
    topic.setdefault("problem", "")
    if not project:
        agent.pop("project")
    return topic, agent


def split_sources(files):
    """Return authored topic/agent files. Verify raw snapshot hashes before this step."""
    if "agents.yaml" not in files and "project.yaml" in files:
        raw = _read_yaml(files["project.yaml"], "project.yaml")
        if isinstance(raw, dict) and isinstance(raw.get("project"), dict) and "deployment" in raw:
            topic, agent = split_manifest(raw, files)
            files = {**files, "project.yaml": yaml_bytes(topic), "agents.yaml": yaml_bytes(agent)}
    return files


@dataclass(frozen=True)
class ProjectConfig:
    root: Path
    raw: dict
    characters: dict
    states: dict
    flows: dict
    tools: dict
    version: str
    common_version: str
    _files: dict = field(repr=False)
    _common: dict = field(repr=False)
    problem: str = ""
    source_reference: dict = field(default_factory=dict, repr=False)

    @property
    def project(self):
        return self.raw["project"]

    @property
    def output_language(self):
        return self.project.get("output_language")

    @property
    def deployment(self):
        return self.raw["deployment"]

    @property
    def project_id(self):
        return self.project["id"]

    @property
    def node_id(self):
        return self.deployment["node_id"]

    @property
    def groups(self):
        return self.deployment["instance_groups"]

    @property
    def triggers(self):
        return self.raw["triggers"]

    @property
    def workflow(self):
        return self.raw.get("workflow")

    @property
    def tasks(self):
        return self.raw.get("tasks")

    @property
    def task_result_rules(self):
        return self._common.get("task_result_rules", ())

    def source_document(self, relative):
        """Return the editable source, without runtime defaults or derived IDs.

        Init, joining and publication must preserve this authored view rather
        than serializing the normalized runtime dictionaries back to YAML.
        """
        if relative not in self._files:
            _error("File is not part of this snapshot", relative)
        text = self.read_text(relative)
        if Path(relative).suffix in {".yaml", ".yml"}:
            return _read_yaml(text, relative)
        if relative.startswith("tools/") and Path(relative).suffix == ".md":
            match = re.match(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)(.*)\Z", text, re.S)
            if match:
                return _read_yaml(match.group(1), relative)
        _error("File is not an editable configuration document", relative)

    def read_text(self, relative: str) -> str:
        if relative not in self._files:
            _error("File is not part of this snapshot", relative)
        try:
            return self._files[relative].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResearchError(
                "config_text", "Required input must be UTF-8", {"path": relative}
            ) from exc

    def prompt_parts(self, prompts, required):
        parts = {label: self.read_text(path) for label, path in prompts.items()}
        for name in required:
            text = self.problem if name == "project.yaml" or name in LEGACY_PROBLEM_PATHS else self.read_text(name)
            parts["必读资料 " + name] = f"# 必读资料　{name}\n{text}"
        return parts

    def resolve(self, group_id, step=None, instance_permissions=None):
        if group_id not in self.groups:
            _error("Unknown instance group", str(group_id))
        group = self.groups[group_id]
        role_id = group["character"]
        role = self.characters[role_id]
        execution = copy.deepcopy(role["execution"])
        for key, val in group.get("execution", {}).items():
            if key == "loop":
                execution["loop"] = {**execution.get("loop", {}), **val}
            else:
                execution[key] = copy.deepcopy(val)
        if "mode" in group.get("execution", {}) and "goal_duration_seconds" not in group["execution"]:
            execution.pop("goal_duration_seconds", None)
        outer_mode = execution.get("mode", "single_round")
        flow = None
        current = {}
        if outer_mode == "flow":
            flow = self.flows[execution["flow"]]
            step_id = step.get("id") if isinstance(step, dict) else step
            if step_id is None:
                current = flow["steps"][0]
            else:
                choices = [x for x in flow["steps"] if x["id"] == step_id]
                if not choices:
                    _error("Unknown flow step", str(step_id))
                current = choices[0]
                if isinstance(step, dict) and dict(step) != dict(current):
                    _error("Step must match the bound configuration", str(step_id))
        elif step is not None:
            _error("Non-flow execution cannot select a step", str(step))
        mode = current.get("mode", outer_mode)
        model = current.get("model", group.get("model", role.get("model")))
        executor = current.get("executor", group.get("executor", role.get("executor")))
        sources = [role, group, current]
        effort = self.deployment.get("defaults", {}).get("reasoning_effort")
        for layer in sources:
            effort = layer.get("reasoning_effort", effort)
        prompts = {label: src["prompt"] for label, src in zip(("角色职责", "实例组要求", "步骤要求"), sources)
                   if src.get("prompt")}
        instructions = []
        for src in sources:
            if "instruction_assets" in src:
                instructions.extend(src["instruction_assets"])
            else:
                # Old adopted profiles used required_assets for both papers and
                # protocols. Recognize only a byte-identical reviewed release.
                known = _legacy_instruction_digests()
                instructions.extend(name for name in src.get("required_assets", ())
                                    if name in known and hashlib.sha256(self._files[name]).hexdigest() in known[name])
        instructions = list(dict.fromkeys(instructions))
        required, reference = [], []
        for src in sources:
            for name in src.get("required_assets", ()):
                if name not in required:
                    required.append(name)
            for name in src.get("reference_assets", ()):
                if name not in reference:
                    reference.append(name)
        explicit_rules = {p for src in sources for p in src.get("instruction_assets", ())}
        if explicit_rules.intersection(required):
            _error("An asset cannot be both instruction and task data in one execution", group_id)
        required = list(dict.fromkeys([*required, *instructions]))
        reference = [name for name in reference if name not in required]
        layers = [copy.deepcopy(role["permissions"])]
        if "permissions" in group:
            layers.append(copy.deepcopy(group["permissions"]))
        if instance_permissions is not None:
            instance_permissions = validate_permissions(
                instance_permissions,
                self.states,
                "instance.permissions",
                role["permissions"],
            )
            layers.append(copy.deepcopy(instance_permissions))
        if "permissions" in current:
            layers.append(copy.deepcopy(validate_permissions(
                current["permissions"], self.states, "step.permissions", role["permissions"]
            )))
        limits = {
            "round": {
                "token_limit": None,
                "execution_time_limit": None,
                "on_limit": "new_session",
            },
            "flow": {
                "token_limit": None,
                "execution_time_limit": None,
                "on_limit": "new_flow",
            },
        }
        for source in [role, group, flow or {}, current]:
            for scope, conf in source.get("limits", {}).items():
                for key in ("token_limit", "execution_time_limit"):
                    val = conf.get(key)
                    old = limits[scope][key]
                    if val is not None:
                        limits[scope][key] = val if old is None else min(old, val)
                if "on_limit" in conf:
                    limits[scope]["on_limit"] = conf["on_limit"]
        return {
            "character": role_id,
            "group": group_id,
            "mode": mode,
            "execution_mode": outer_mode,
            "goal_duration_seconds": (current if flow else execution).get("goal_duration_seconds") if mode == "goal" else None,
            "reasoning_effort": effort,
            "model": model,
            "executor": executor,
            "prompt": "\n\n".join(self.prompt_parts(prompts, required).values()),
            "prompt_files": prompts,
            "instruction_assets": instructions,
            "required_assets": required,
            "reference_assets": reference,
            "permissions_layers": layers,
            "tools_selections": [
                copy.deepcopy(src.get("tools", "all")) for src in sources
            ],
            "required_tools": list(
                dict.fromkeys(
                    [
                        *role.get("required_tools", ()),
                        *current.get("required_tools", ()),
                    ]
                )
            ),
            "limits": limits,
            "flow_id": flow["id"] if flow else None,
            "step_id": current.get("id"),
            "session": copy.deepcopy(
                current.get("session", execution.get("session", {"action": "new"}))
            ),
            "role_config": copy.deepcopy(role),
            "group_config": copy.deepcopy(group),
            "step_config": copy.deepcopy(current),
            "execution": execution,
            "config_version": self.version,
            "state_input": current.get("state_input"),
            "input_from_step": current.get("input_from_step"),
            "task_ref_output": current.get("task_ref_output"),
            "output": copy.deepcopy(current.get("output")),
            "output_material": current.get("output_material"),
            "shared_folders": shared_workspace.resolve_for_group(
                self.root,
                self.deployment,
                group,
                execution.get("environment", "isolated"),
            ),
        }


def load_project(path, *, baseline=None) -> ProjectConfig:
    try:
        return _load_project(path, baseline=baseline)
    except ResearchError:
        raise
    except OSError as exc:
        raise ResearchError(
            "config_read",
            "Configuration files could not be read",
            {"reason": type(exc).__name__},
        ) from exc
    except (TypeError, KeyError, ValueError, RecursionError) as exc:
        raise ResearchError(
            "config_invalid",
            "Configuration contains a malformed field or reference",
            {"reason": type(exc).__name__},
        ) from exc


def _load_project(path, *, baseline=None) -> ProjectConfig:
    root = workspace_root(path)
    local = local_directory(root)
    def read_files(directory):
        loaded = {}
        for name, file in config_paths(directory).items():
            if file.stat().st_size > MAX_FILE_BYTES:
                _error("Configuration file exceeds size limit", name)
            loaded[name] = file.read_bytes()
        return loaded

    with open_config_reference(local) as (ref, base):
        files = read_files(base) if base else {}
    if ref and "snapshot" in ref and content_digest(files) != ref["snapshot"]:
        _error("Cached configuration differs from the signed snapshot", str(base), "publication_checksum")
    overrides = read_files(local)
    if base and "project.yaml" in files and "agents.yaml" in files and not (root / "project.yaml").exists():
        for old_path in LEGACY_PROBLEM_PATHS:
            if old_path in overrides:
                topic = _read_yaml(files["project.yaml"], "project.yaml")
                topic["problem"] = overrides[old_path].decode("utf-8")
                files["project.yaml"] = yaml_bytes(topic)
                break
    if base:
        # Resolve the old full-document override before extracting its problem asset.
        if "agents.yaml" not in files and "agents.yaml" not in overrides:
            files = split_sources({**files, **overrides})
            overrides = {}
        else:
            files = split_sources(files)
            if "project.yaml" in overrides and "agents.yaml" not in overrides:
                legacy = _read_yaml(overrides["project.yaml"], "project.yaml")
                if isinstance(legacy, dict) and "deployment" in legacy:
                    topic, agent = split_manifest(legacy, {**files, **overrides})
                    overrides.update({"agents.yaml": yaml_bytes(agent), "project.yaml": yaml_bytes(topic)})
    files.update(overrides)
    if local != root:
        task_file = root / "project.yaml"
        if task_file.is_symlink():
            _error("Unsafe task file", str(task_file))
        if task_file.exists():
            if not task_file.is_file() or task_file.stat().st_size > MAX_FILE_BYTES:
                _error("Invalid task file", str(task_file))
            task_bytes = task_file.read_bytes()
            if (local / "project.yaml").exists():
                legacy = _read_yaml((local / "project.yaml").read_bytes(), "config/project.yaml")
                if not isinstance(legacy, dict) or "deployment" not in legacy:
                    _error("Conflicting task documents", str(root))
                old_topic, old_agents = split_manifest(legacy, files)
                if yaml_bytes(old_topic) != task_bytes or yaml_bytes(old_agents) != overrides.get("agents.yaml"):
                    _error("Conflicting task and legacy configuration", str(root))
            files["project.yaml"] = task_bytes
    from ..spaces import location, STATE
    topic_root,space_key = location(root)
    if space_key:
        topic_file = topic_root / "project.yaml"
        if topic_file.is_symlink() or topic_file.stat().st_size > MAX_FILE_BYTES:
            _error("Unsafe project topic", str(topic_file))
        files["project.yaml"] = topic_file.read_bytes()
    files = split_sources(files)
    if not {"project.yaml", "agents.yaml"} <= files.keys():
        _error("Missing project.yaml or agents.yaml", str(root))
    topic = _object(_read_yaml(files["project.yaml"], "project.yaml"),
                    {"id", "name", "problem", "output_language"}, "project.yaml", {"id"})
    for key in ("name", "problem"):
        if key in topic and not isinstance(topic[key], str):
            _error("Expected text", "project.yaml." + key)
    if "output_language" in topic:
        validate_output_language(topic["output_language"])
    raw = _read_yaml(files["agents.yaml"], "agents.yaml")
    if not isinstance(raw, dict):
        _error("Expected agent configuration", "agents.yaml")
    rules = raw.get("project", {})
    if not isinstance(rules, dict) or {"id", "name", "problem", "output_language"}.intersection(rules):
        _error("Task identity and text belong in project.yaml", "agents.yaml.project")
    raw["project"] = {**rules, **{k: topic[k] for k in ("id", "name", "output_language") if k in topic}}
    _object(
        raw,
        {"name", "project", "executors", "model_policies", "triggers", "deployment", "workflow", "tasks"},
        "agents.yaml",
        {"project", "deployment"},
    )
    if "name" in raw and (not isinstance(raw["name"], str) or not raw["name"].strip() or len(raw["name"]) > 120):
        _error("Agent configuration name must be 1 to 120 characters", "agents.yaml.name")
    raw.setdefault("executors", {})
    raw.setdefault("model_policies", {})
    raw.setdefault("triggers", {})
    project = _object(
        raw["project"],
        {"id", "master_node_id", "network", "limits", "completion", "name", "output_language"},
        "project",
        {"id"},
    )
    _id(project["id"], "project.id")
    # These are runtime views. source_document() retains only authored choices.
    project["participation"] = "network" if "network" in project else "single_node"
    project.setdefault("limits", {})
    _object(
        project["limits"], {"token_limit", "execution_time_limit"}, "project.limits"
    )
    _limits({"round": project["limits"]}, "project.limits")
    deployment = _object(
        raw["deployment"],
        {
            "node_id",
            "node_profile",
            "execution_source",
            "allow_host_environment",
            "network",
            "state_directory",
            "defaults",
            "instance_groups",
            "extensions",
            "shared_folders",
        },
        "deployment",
        {"instance_groups"},
    )
    if project["participation"] == "single_node":
        deployment.setdefault("node_id", "local")
    elif "node_id" not in deployment:
        _error("A networked project must identify its node", "deployment.node_id")
    _id(deployment["node_id"], "deployment.node_id")
    if "node_profile" in deployment:
        validate_node_profile(deployment["node_profile"])
    deployment.setdefault("execution_source", "configured_executor")
    _choice(
        deployment["execution_source"],
        {"configured_executor", "host"},
        "deployment.execution_source",
    )
    if "allow_host_environment" in deployment:
        _bool(deployment["allow_host_environment"], "deployment.allow_host_environment")
    deployment.setdefault("allow_host_environment", False)
    if "shared_folders" in deployment:
        deployment["shared_folders"] = shared_workspace.compile_folders(
            topic_root, deployment["shared_folders"]
        )
    defaults = deployment.setdefault("defaults", {})
    _object(defaults, {"model", "executor", "reasoning_effort"}, "deployment.defaults")
    _reasoning_effort(defaults, "deployment.defaults")
    for key, value in defaults.items():
        if not isinstance(value, str) or not value.strip():
            _error(
                "Execution default must be nonempty text", "deployment.defaults." + key
            )
    directory = deployment.get("state_directory", ".cordate/data")
    if not isinstance(directory, str) or not directory:
        _error("State directory must be nonempty text", "deployment.state_directory")
    if space_key:
        directory = os.path.relpath(topic_root / STATE / space_key, root)
    deployment["state_storage"] = {"adapter": "sqlite", "directory": directory}
    _strings(deployment.get("extensions", []), "deployment.extensions")
    for extension in deployment.get("extensions", []):
        if extension.startswith("script:"):
            from cordate.tools.project_scripts import parse_reference

            script, _ = parse_reference(extension)
            if script not in files:
                _error("Project extension script is missing", script)
        else:
            _id(extension, "deployment.extensions")
    if project["participation"] == "single_node":
        if "network" in deployment:
            _error(
                "Local network settings require project.network", "deployment.network"
            )
        project.setdefault("master_node_id", deployment["node_id"])
        if project["master_node_id"] not in (None, deployment["node_id"]):
            _error("Single-node master must be this node", "project.master_node_id")
    else:
        network = _object(
            project["network"],
            {"mode", "initial_node_id", "join"},
            "project.network",
            {"initial_node_id"},
        )
        _choice(
            network.setdefault("mode", "centralized"), {"centralized", "decentralized"}, "project.network.mode"
        )
        _id(network["initial_node_id"], "project.network.initial_node_id")
        project.setdefault("master_node_id", network["initial_node_id"])
        if network["mode"] == "centralized" and not project["master_node_id"]:
            _error("Centralized project needs a master", "project.master_node_id")
        network.setdefault("join", "invite")
        _choice(network["join"], {"invite", "open"}, "project.network.join")
        network["transport"] = {
            "adapter": "iroh",
            "application_protocol": "cordate-network/1",
        }
        local = deployment.setdefault("network", {})
        _object(
            local, {"endpoint_key_ref", "join_info_file", "iroh"}, "deployment.network"
        )
        local.setdefault("endpoint_key_ref", ".cordate/endpoint.key")
        local.setdefault("join_info_file", None)
        if (
            not isinstance(local["endpoint_key_ref"], str)
            or not local["endpoint_key_ref"]
        ):
            _error(
                "Endpoint key reference must be a nonempty path", "deployment.network"
            )
        if local["join_info_file"] is not None and (
            not isinstance(local["join_info_file"], str) or not local["join_info_file"]
        ):
            _error(
                "join_info_file must be a nonempty path or null", "deployment.network"
            )
        io = local.setdefault("iroh", {})
        _object(
            io,
            {"relay_profile", "address_lookup", "relay_urls", "bind_addr"},
            "deployment.network.iroh",
        )
        io.setdefault("relay_profile", "public_free")
        io.setdefault(
            "address_lookup",
            "public_default" if io["relay_profile"] == "public_free" else "disabled",
        )
        _choice(
            io["relay_profile"],
            {"public_free", "disabled", "custom"},
            "deployment.network.iroh.relay_profile",
        )
        _choice(
            io["address_lookup"],
            {"public_default", "disabled"},
            "deployment.network.iroh.address_lookup",
        )
        if io["relay_profile"] == "custom":
            _strings(io.get("relay_urls"), "deployment.network.iroh.relay_urls")
            if not io["relay_urls"]:
                _error("Custom relay list cannot be empty", "deployment.network.iroh")
            for url in io["relay_urls"]:
                parsed = urlsplit(url)
                if (
                    parsed.scheme != "https"
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                ):
                    _error(
                        "Relay URLs must be HTTPS without embedded credentials",
                        "deployment.network.iroh.relay_urls",
                    )
        elif "relay_urls" in io:
            _error(
                "relay_urls is only valid for custom relays", "deployment.network.iroh"
            )
    if project["master_node_id"] is not None:
        _id(project["master_node_id"], "project.master_node_id")
    if not isinstance(raw["executors"], dict):
        _error("executors must be a mapping", "executors")
    for executor_id, executor in raw["executors"].items():
        _id(executor_id, "executors")
        _object(
            executor,
            {
                "kind",
                "command",
                "env",
                "base_url",
                "api_key_env",
                "provider",
                "options",
            },
            "executors." + executor_id,
            {"kind"},
        )
        _choice(
            executor["kind"],
            {"deepseek_harness", "codex", "claude", "pi", "custom_api"},
            "executors." + executor_id,
        )
        if executor["kind"] == "pi" and set(executor) - {"kind", "env", "options"}:
            _error("Configure Pi providers and credentials in the local Pi model registry", "executors." + executor_id)
        for name in (
            "command",
            "base_url",
            "api_key_env",
            "provider",
        ):
            if name in executor and (
                not isinstance(executor[name], str) or not executor[name]
            ):
                _error(
                    "Executor settings must be nonempty strings",
                    "executors." + executor_id + "." + name,
                )
        if "env" in executor and (
            not isinstance(executor["env"], dict)
            or any(not isinstance(v, str) for v in executor["env"].values())
        ):
            _error("Executor env must map names to strings", "executors." + executor_id)
        options = executor.get("options", {})
        supported_options = {
            "codex": {"protocol"},
            "claude": set(),
            "pi": {"temperature", "reasoning_effort"},
            "deepseek_harness": {
                "reasoning_effort",
                "max_output_tokens",
                "initialize_timeout_seconds",
            },
            "custom_api": {
                "auth",
                "max_output_tokens",
                "reasoning",
                "text",
                "temperature",
                "reconnect_attempts",
            },
        }[executor["kind"]]
        _object(options, supported_options, "executors." + executor_id + ".options")
        if "protocol" in options:
            _choice(options["protocol"], {"exec", "app_server"}, "executors." + executor_id + ".options.protocol")
        for name in ("max_output_tokens", "reconnect_attempts"):
            if name in options:
                _count(
                    options[name],
                    "executors." + executor_id + ".options." + name,
                    1 if name == "max_output_tokens" else 0,
                )
        if "initialize_timeout_seconds" in options:
            value = options["initialize_timeout_seconds"]
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                _error(
                    "Initialization timeout must be positive",
                    "executors." + executor_id,
                )
        if "reasoning_effort" in options and not isinstance(
            options["reasoning_effort"], str
        ):
            _error("Reasoning effort must be text", "executors." + executor_id)
        if "temperature" in options and (
            type(options["temperature"]) not in (int, float)
            or not 0 <= options["temperature"] <= 2
        ):
            _error(
                "Temperature must be between zero and two", "executors." + executor_id
            )
        for name in ("reasoning", "text"):
            if name in options and not isinstance(options[name], dict):
                _error(
                    "Provider request options must be objects",
                    "executors." + executor_id + "." + name,
                )
        if "auth" in options:
            auth = _object(
                options["auth"],
                {
                    "type",
                    "access_token_env",
                    "token_file",
                    "token_url",
                    "authorization_url",
                    "client_id",
                    "client_secret_env",
                    "redirect_uri",
                    "scope",
                },
                "executors." + executor_id + ".auth",
            )
            _choice(
                auth.get("type", "api_key"),
                {"api_key", "oauth", "chatgpt_plan"},
                "executors." + executor_id + ".auth.type",
            )
            if auth.get("type") == "chatgpt_plan" and set(auth) - {
                "type",
                "token_file",
            }:
                _error(
                    "ChatGPT plan authentication stores only its local token-file reference",
                    "executors." + executor_id + ".auth",
                )
            for name, value in auth.items():
                if not isinstance(value, str) or not value:
                    _error(
                        "Authentication settings must be nonempty strings",
                        "executors." + executor_id + ".auth." + name,
                    )
    if not isinstance(raw["model_policies"], dict):
        _error("model_policies must be a mapping", "model_policies")
    for policy_id, policy in raw["model_policies"].items():
        _object(
            policy,
            {"allowed_model_ids", "allowed_sources"},
            "model_policies." + policy_id,
            {"allowed_model_ids"},
        )
        _strings(policy["allowed_model_ids"], "model_policies." + policy_id)
        if not policy["allowed_model_ids"]:
            _error("Model policy cannot be empty", "model_policies." + policy_id)
        if "allowed_sources" in policy:
            _strings(
                policy["allowed_sources"],
                "model_policies." + policy_id + ".allowed_sources",
            )
            if not policy["allowed_sources"]:
                _error(
                    "Allowed execution sources cannot be empty",
                    "model_policies." + policy_id,
                )

    catalogs = {}
    for dirname in ("states", "characters", "flows"):
        objects = {}
        for name, content in sorted(files.items()):
            parts = Path(name).parts
            if (
                len(parts) != 2
                or parts[0] != dirname
                or Path(name).suffix not in (".yaml", ".yml")
            ):
                continue
            value = _read_yaml(content, name)
            if not isinstance(value, dict):
                _error("Configuration document must be an object", name)
            if "id" in value:
                _error(
                    "Object identity comes from its filename; remove id",
                    name,
                    "unknown_field",
                )
            value["id"] = scheme_name(Path(name).stem, name)
            if value["id"] in objects:
                _error("Duplicate object ID", name)
            objects[value["id"]] = value
        catalogs[dirname] = objects
    states, characters, flows = (catalogs[k] for k in ("states", "characters", "flows"))
    workflow = compile_workflow(raw, states, characters)
    tasks = compile_tasks(raw, states, characters)
    goal_materials = [name for name, state in states.items() if state.get("kind") == "project_goal"]
    if len(goal_materials) > 1:
        _error("每个方案只能设置一份项目目标状态材料", "states")
    for name, state in states.items():
        _object(
            state,
            {
                "id",
                "name",
                "kind",
                "scope",
                "domain_fields",
                "topic_workflow",
                "initial_status",
                "status_values",
                "status_transitions",
                "status_requirements",
                "record_types",
                "disclose_submission_schema",
                "show_in_web",
                "graph_links",
                "offline_append",
                "phase_roles",
                "proposal",
                "folder",
                "directory",
            },
            "states." + name,
            {"kind", "domain_fields"},
        )
        if "name" in state:
            if not isinstance(state["name"], str):
                _error("Material name must be text", "states." + name + ".name")
            if not state["name"].strip():
                state.pop("name")
        state.setdefault("name", name)
        state.setdefault("scope", "shared")
        _bool(state.setdefault("show_in_web", True), "states." + name + ".show_in_web")
        _choice(
            state["kind"],
            {"graph", "list", "message_board", "document", "project_goal"} | FILE_MATERIAL_KINDS,
            "states." + name + ".kind",
        )
        _choice(
            state["scope"], {"shared", "node_private", "instance_private"}, "states." + name + ".scope"
        )
        if "offline_append" in state:
            _bool(state["offline_append"], "states." + name + ".offline_append")
            if state["offline_append"] and state["scope"] != "shared":
                _error("Offline append applies to shared materials", "states." + name)
        if "disclose_submission_schema" in state:
            _bool(
                state["disclose_submission_schema"],
                "states." + name + ".disclose_submission_schema",
            )
        if "record_types" in state:
            _strings(state["record_types"], "states." + name + ".record_types")
            supported = {
                "project_goal": {"item"},
                "graph": {"node", "edge"},
                "list": {"item", "file"},
                "folder": {"item", "file"},
                "other": {"item", "file"},
                "message_board": {"message", "file"},
                "document": {"document", "file"},
            }[state["kind"]]
            if not state["record_types"] or not set(state["record_types"]).issubset(
                supported
            ):
                _error(
                    "Record types do not match the material kind",
                    "states." + name + ".record_types",
                )
        if state["kind"] in FILE_MATERIAL_KINDS:
            from ..shared_folder import MATERIAL, relative_path

            path = "states." + name
            if (state["scope"] == "instance_private" or state.get("proposal") or state.get("offline_append")
                    or (name == MATERIAL and (state["kind"] != "folder" or state["scope"] != "shared"))):
                _error("文件材料仅支持项目共享或节点私有，文件通过目录直接写入", path)
            if name != MATERIAL:
                directory = state.setdefault("directory", name)
                try:
                    normalized = relative_path(directory)
                except ResearchError:
                    _error("目录名称必须是有效的单级文件夹名称", path + ".directory")
                if "/" in normalized or normalized != directory:
                    _error("目录名称必须是单级文件夹名称", path + ".directory")
                if state["domain_fields"] != {}:
                    _error("文件材料不定义业务字段", path + ".domain_fields")
                state["domain_fields"] = {"path": {"type":"string", "required":True, "description":"文件或文件夹的相对路径。"}}
            elif "directory" in state:
                _error("原有共享目录固定保存在课题的 shared-folder 下", path + ".directory")
            definition = state["domain_fields"].get("path") if isinstance(state["domain_fields"], dict) else None
            if not isinstance(definition, dict) or definition.get("type") != "string" or not definition.get("required"):
                _error("文件材料需要一个内部文件路径", path)
        elif "directory" in state:
            _error("只有文件材料可以指定目录名称", "states." + name + ".directory")
        if "folder" in state and state["kind"] != "other":
            _error("只有其他材料可以放入文件夹", "states." + name + ".folder")
        if not isinstance(state["domain_fields"], dict):
            _error("domain_fields must be a mapping", "states." + name)
        for key, definition in state["domain_fields"].items():
            domain_field_name(key, "states." + name + ".domain_fields")
            _object(
                definition,
                {
                    "type",
                    "required",
                    "description",
                    "items",
                    "enum",
                    "minimum",
                    "maximum",
                    "minLength",
                    "maxLength",
                    "minItems",
                    "maxItems",
                    "uniqueItems",
                    "same_topic",
                    "reference_where",
                    "requires",
                },
                "states." + name + "." + key,
                {"type", "description"},
            )
            _choice(
                definition["type"],
                {
                    "string",
                    "integer",
                    "number",
                    "boolean",
                    "array",
                    "object",
                    "record_ref",
                },
                "states." + name + "." + key + ".type",
            )
            definition.setdefault("required", False)
            _bool(definition["required"], "states." + name + "." + key)
            if (
                not isinstance(definition["description"], str)
                or not definition["description"].strip()
            ):
                _error(
                    "Every domain field needs a description",
                    "states." + name + "." + key,
                )
            if definition["type"] == "array":
                _choice(
                    definition.get("items"),
                    {"string", "integer", "number", "boolean", "object", "record_ref"},
                    "states." + name + "." + key + ".items",
                )
            elif "items" in definition:
                _error(
                    "items only applies to an array field", "states." + name + "." + key
                )
            if "same_topic" in definition:
                path = f"states.{name}.{key}.same_topic"
                _bool(definition["same_topic"], path)
                if state["kind"] != "message_board" or not (
                    definition["type"] == "record_ref"
                    or (definition["type"] == "array" and definition.get("items") == "record_ref")
                ):
                    _error("same_topic applies to post references on a message board", path)
            if "requires" in definition:
                _strings(definition["requires"], "states." + name + "." + key + ".requires")
                if set(definition["requires"]) - state["domain_fields"].keys() or key in definition["requires"]:
                    _error("关联的必填字段必须是本材料的其他业务字段", name + "." + key)
            if "reference_where" in definition:
                path = "states." + name + "." + key + ".reference_where"
                if not (
                    definition["type"] == "record_ref"
                    or (definition["type"] == "array" and definition.get("items") == "record_ref")
                ):
                    _error("reference_where only applies to record references", path)
                _validate_reference_where(definition["reference_where"], states, path)
            field_schema = {
                k: v for k, v in definition.items() if k not in {"required", "items", "reference_where", "same_topic", "requires"}
            }
            if field_schema["type"] == "record_ref":
                field_schema["type"] = "object"
            elif field_schema["type"] == "array":
                field_schema["items"] = {
                    "type": (
                        "object"
                        if definition["items"] == "record_ref"
                        else definition["items"]
                    )
                }
            validate_json_schema(field_schema, "states." + name + "." + key)
        if "graph_links" in state:
            path = f"states.{name}.graph_links"
            links = state["graph_links"]
            if state["kind"] != "graph" or not isinstance(links, dict):
                _error("graph_links requires a graph and a mapping of reference fields to directions", path)
            for field_name, direction in links.items():
                definition = state["domain_fields"].get(field_name, {})
                if definition.get("type") != "record_ref" and definition.get("items") != "record_ref":
                    _error("Graph links must name a declared record reference or reference array", path)
                _choice(direction, {"incoming", "outgoing"}, path + "." + field_name)
        if "status_values" in state:
            _strings(state["status_values"], "states." + name + ".status_values")
        if state.get("initial_status") is not None and state[
            "initial_status"
        ] not in state.get("status_values", ()):
            _error("Unknown initial status", "states." + name)
        if uses_status_transitions(state):
            _transitions(state.get("status_transitions", []), state, "states." + name + ".status_transitions")
        else:
            state.pop("status_transitions", None)
        if "proposal" in state:
            workflow = state["proposal"]
            path = "states." + name + ".proposal"
            _object(workflow, {"pending", "returned"}, path, {"pending", "returned"})
            _strings(workflow["returned"], path + ".returned")
            pending = workflow["pending"]
            accepted = state.get("initial_status")
            _choice(pending, set(state.get("status_values", ())), path + ".pending")
            outcomes = [accepted, *workflow["returned"]]
            transitions = state.get("status_transitions", ())
            if (not accepted or not workflow["returned"] or pending in outcomes or len(set(outcomes)) != len(outcomes)
                    or any(not any(pending in t["from"] and t["to"] == out for t in transitions) for out in outcomes)):
                _error("Proposal review requires transitions from pending to the formal initial status and each return status", path)
        if state["kind"] == "project_goal":
            path = "states." + name
            phases = state.get("status_values", [])
            initial = state.get("initial_status")
            if state["scope"] != "shared" or state.get("offline_append") or state.get("proposal"):
                _error("项目目标需使用共同确认的共享材料", path)
            if not initial or initial == "complete" or "complete" not in phases:
                _error("项目目标需要初始阶段和终态 complete", path)
            if any(f.get("required") for f in state["domain_fields"].values()):
                _error("目标初始记录自动建立，业务字段须为可选", path)
            roles = state.get("phase_roles")
            if not isinstance(roles, dict) or set(roles) - {"complete"} != set(phases) - {"complete"}:
                _error("请为每个工作阶段选择运行角色", path + ".phase_roles")
            for phase, allowed in roles.items():
                _strings(allowed, path + ".phase_roles." + phase)
                if set(allowed) - set(characters) or (phase == "complete" and allowed):
                    _error("阶段只能选用已定义角色，complete 停止全部角色", path)
            transitions = state.get("status_transitions", [])
            if any("complete" in t["from"] for t in transitions):
                _error("项目完成后不能再切换阶段", path)
            if not any(t["to"] == "complete" for t in transitions):
                _error("请提供进入 complete 的转换", path)
        elif "phase_roles" in state:
            _error("phase_roles 只适用于项目目标状态", "states." + name)
        if "topic_workflow" in state:
            path = f"states.{name}.topic_workflow"
            _bool(state["topic_workflow"], path)
            if state["topic_workflow"] and (state["kind"] != "message_board" or not state.get("initial_status") or state.get("proposal")):
                _error("主题工作流需要留言板和初始状态，并通过主题回复完成审核", path)
        if "status_requirements" in state:
            requirements = state["status_requirements"]
            path = "states." + name + ".status_requirements"
            if not isinstance(requirements, dict):
                _error("Status requirements must map declared statuses", path)
            for status, constraints in requirements.items():
                if status not in state.get("status_values", ()):
                    _error("Unknown required status", path)
                _object(constraints, {"reason", "evidence_refs", "evidence_where", "evidence_subject", "where"}, path + "." + status)
                for key, value in constraints.items():
                    if key == "where":
                        if not isinstance(value, dict) or not value:
                            _error("结果需要一个业务字段条件", path)
                        for field, expected in value.items():
                            if not isinstance(field,str) or not field.startswith("domain.") or not isinstance(expected,(str,bool,int,float)):
                                _error("结果条件只比较业务字段的具体值", path)
                            _field_path(field, state, path)
                    elif key == "evidence_where":
                        _validate_reference_where(value, states, path + "." + status + "." + key)
                    elif key == "evidence_subject":
                        where = constraints.get("evidence_where")
                        target = where.get("material") if isinstance(where, dict) else None
                        fields = states.get(target, {}).get("domain_fields", {}) if isinstance(target, str) else {}
                        if not isinstance(value, str) or fields.get(value, {}).get("type") != "record_ref":
                            _error("依据须通过指定材料的 record_ref 字段引用当前记录", path + "." + status)
                    else:
                        _bool(value, path + "." + status + "." + key)
    storage_slots = set()
    for name, state in states.items():
        if state["kind"] not in FILE_MATERIAL_KINDS or "directory" not in state:
            continue
        parent = state.get("folder")
        if "folder" in state:
            scheme_name(parent, "states." + name + ".folder")
            target = states.get(parent, {})
            if target.get("kind") != "folder" or target["scope"] != state["scope"]:
                _error("请选择可见范围相同的文件夹", "states." + name + ".folder")
        slot = (state["scope"], state["kind"], parent, state["directory"].casefold())
        if slot in storage_slots:
            _error("同一位置已有同名目录", "states." + name + ".directory")
        storage_slots.add(slot)
    tools = {}
    for name, content in sorted(files.items()):
        parts = Path(name).parts
        if len(parts) != 2 or parts[0] != "tools" or not name.endswith(".md"):
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResearchError(
                "config_text", "Tool definitions must be UTF-8", {"path": name}
            ) from exc
        match = re.match(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)(.*)\Z", text, re.S)
        if not match:
            _error("Tool document requires YAML frontmatter", name)
        spec = _read_yaml(match.group(1), name)
        _object(
            spec,
            {
                "id",
                "description",
                "input_schema",
                "output_schema",
                "implementation",
                "execution",
                "ends_round",
            },
            name,
            {"description", "input_schema", "output_schema", "implementation"},
        )
        spec.setdefault("id", Path(name).stem)
        if spec["id"] not in {"custom." + Path(name).stem, Path(name).stem}:
            _error("Custom tool ID must match filename", name)
        _id(spec["id"], name + ".id")
        if spec["id"].startswith("state.") or spec["id"] in (TASK_TOOLS | TASK_MANAGE_TOOLS | CLAIM_TOOLS | AGENT_TOOLS | WORKSPACE_TOOLS | SHARED_TOOLS):
            _error("The state namespace is reserved for core tools", name)
        if spec["id"] in tools:
            _error("Duplicate tool ID", name)
        for key in ("description", "implementation"):
            if not isinstance(spec[key], str) or not spec[key].strip():
                _error("Tool field must be nonempty", name + "." + key)
        if spec["implementation"].startswith("script:"):
            from cordate.tools.project_scripts import parse_reference

            script, _ = parse_reference(spec["implementation"])
            if script not in files:
                _error("Project tool script is missing", script)
            spec.setdefault("execution", "thread")
            _choice(
                spec["execution"], {"thread", "async", "process"}, name + ".execution"
            )
        elif "execution" in spec:
            _error("execution is declared here only for a script implementation", name)
        for key in ("input_schema", "output_schema"):
            validate_json_schema(spec[key], name + "." + key)
        if spec["input_schema"]["type"] != "object":
            _error("Tool arguments must be an object", name)
        for key, param in spec["input_schema"].get("properties", {}).items():
            if not param.get("description"):
                _error("Tool input fields require descriptions", name + "." + key)
        if "ends_round" in spec:
            _bool(spec["ends_round"], name + ".ends_round")
        spec["documentation"] = match.group(2).strip()
        spec["path"] = name
        tools[spec["id"]] = spec
    catalog = STATE_TOOLS | TASK_TOOLS | TASK_MANAGE_TOOLS | CLAIM_TOOLS | AGENT_TOOLS | WORKSPACE_TOOLS | SHARED_TOOLS | set(tools)
    if not any(schema.get("proposal") for schema in states.values()):
        catalog = catalog - {"state.propose"}

    def paths(conf, label):
        _reasoning_effort(conf, label)
        if "prompt" in conf:
            value = conf["prompt"]
            if (
                not isinstance(value, str)
                or value not in files
                or not value.startswith("prompts/")
            ):
                _error("Prompt must name a package prompts file", label + ".prompt")
            try:
                files[value].decode("utf-8")
            except UnicodeDecodeError:
                _error("Prompt must be UTF-8", label + ".prompt")
        for key in ("required_assets", "reference_assets", "instruction_assets"):
            if key in conf:
                _strings(conf[key], label + "." + key)
                for value in conf[key]:
                    if value not in files or (value != "project.yaml" and not value.startswith(("assets/", "tools/"))):
                        _error("Unknown controlled reference", label + "." + key)
                    if key == "instruction_assets" and (not value.startswith("assets/") or value in LEGACY_PROBLEM_PATHS):
                        _error("Instruction assets must be authored protocols under assets/", label + "." + key)
                    if key in {"required_assets", "instruction_assets"}:
                        try:
                            files[value].decode("utf-8")
                        except UnicodeDecodeError:
                            _error("Required asset must be UTF-8", value)

    for role_id, role in characters.items():
        _object(
            role,
            {
                "id",
                "name",
                "prompt",
                "instruction_assets",
                "required_assets",
                "reference_assets",
                "permissions",
                "permission_limits",
                "execution",
                "placement",
                "model_policy",
                "model",
                "reasoning_effort",
                "executor",
                "project_concurrency_limit",
                "tools",
                "required_tools",
                "limits",
                "task_completion",
                "capabilities",
            },
            "characters." + role_id,
            set(),
        )
        if "capabilities" in role:
            _capabilities(role["capabilities"], "characters." + role_id + ".capabilities")
        if "name" in role:
            if not isinstance(role["name"], str):
                _error("Role name must be nonempty text", role_id + ".name")
            if not role["name"].strip():
                role.pop("name")
        role.setdefault("name", role_id)
        role.setdefault("prompt", "prompts/" + role_id + ".md")
        paths(role, role_id)
        role.setdefault("permissions", {})
        limits = role.pop("permission_limits", None)
        if isinstance(limits, str):
            if limits != "characters/permission-limits.json" or limits not in files:
                _error("Missing character permission limits", role_id + ".permission_limits")
            preset = _read_yaml(files[limits], limits)
            if not isinstance(preset, dict) or not isinstance(preset.get(role_id), dict):
                _error("Missing permission limits for this role", role_id + ".permission_limits")
            limits = preset[role_id]
        role["permissions"] = validate_permissions(
            role["permissions"], states, role_id + ".permissions",
            limits=limits,
        )
        role["private_states"] = sorted(
            {
                material
                for grants in role["permissions"].values()
                for material in grants
                if states[material]["scope"] == "instance_private"
            }
        )
        role.setdefault("placement", "any_node")
        _choice(role["placement"], {"any_node", "master_only"}, role_id + ".placement")
        if "project_concurrency_limit" in role:
            _count(
                role["project_concurrency_limit"],
                role_id + ".project_concurrency_limit",
                1,
            )
        if (
            role.get("model_policy") is not None
            and role["model_policy"] not in raw["model_policies"]
        ):
            _error("Unknown model policy", role_id)
        role.setdefault("tools", "all")
        selection = _tools_selection(role["tools"], catalog, role_id + ".tools")
        role.setdefault("required_tools", [])
        _strings(role["required_tools"], role_id + ".required_tools")
        if not set(role["required_tools"]).issubset(selection):
            _error("Required tool is not permitted", role_id)
        role.setdefault("execution", {})
        _execution(role["execution"], role_id + ".execution")
        role["execution"].setdefault("mode", "single_round")
        role["execution"].setdefault("environment", "isolated")
        role["execution"].setdefault("loop", {"max_cycles": None})
        role["execution"]["loop"].setdefault("max_cycles", None)
        role["execution"]["loop"].setdefault("interval_seconds", None)
        if (
            role["execution"]["mode"] == "flow"
            and role["execution"].get("flow") not in flows
        ):
            _error("Unknown role flow", role_id)
        if "limits" in role:
            _limits(role["limits"], role_id + ".limits")
        if "task_completion" in role:
            complete = _object(
                role["task_completion"],
                {"material", "status_in", "field", "values", "writer_roles", "after_round"},
                role_id + ".task_completion",
                {"material", "field", "values"} if isinstance(role["task_completion"], dict) and "field" in role["task_completion"] else {"status_in"},
            )
            custom = "field" in complete
            if ("values" in complete) != custom or ("status_in" in complete) == custom:
                _error("完成条件只能选择一种结果来源", role_id)
            if custom:
                domain_field_name(complete["field"], role_id + ".task_completion.field")
            outcomes = complete["values"] if custom else complete["status_in"]
            _strings(outcomes, role_id + ".task_completion")
            if "after_round" in complete:
                _bool(complete["after_round"], role_id + ".task_completion.after_round")
            if not outcomes:
                _error("Completion needs at least one terminal status", role_id)
            if "material" in complete:
                if states.get(complete["material"], {}).get("scope") != "shared":
                    _error("Task completion requires shared material", role_id)
                if not set(outcomes).issubset(completion_values(complete, states[complete["material"]])):
                    _error("Unknown completion status", role_id)
            if "writer_roles" in complete:
                _strings(
                    complete["writer_roles"], role_id + ".task_completion.writer_roles"
                )
                if not set(complete["writer_roles"]).issubset(characters):
                    _error("Unknown completion writer", role_id)

    grant_workflow_permissions(workflow, characters, states)
    grant_task_permissions(tasks, characters, states)
    triggers = raw["triggers"]
    if not isinstance(triggers, dict):
        _error("triggers must map rule IDs to rules", "triggers")
    for trigger_id, trigger in triggers.items():
        scheme_name(trigger_id, "triggers")
        label = "triggers." + trigger_id
        _object(trigger, {"material", "where", "roles", "discussion", "result"}, label, {"material", "roles"})
        if "discussion" in trigger:
            discussion = trigger["discussion"]
            if isinstance(discussion, dict):
                _object(discussion, {"wake"}, label + ".discussion", {"wake"})
                _bool(discussion["wake"], label + ".discussion.wake")
            else:
                _bool(discussion, label + ".discussion")
        material = trigger["material"]
        if states.get(material, {}).get("scope") != "shared":
            _error("Triggers require shared material", label + ".material")
        where = trigger.setdefault("where", {})
        if not isinstance(where, dict):
            _error("Trigger where must be an equality mapping", label + ".where")
        schema = states[material]
        if "result" in trigger:
            result = trigger["result"]
            if schema["kind"] not in {"list", "graph", "document", "text"}:
                _error("交接结论需要可记录状态的科研材料", label + ".result")
            if result == "review":
                if not schema.get("proposal"):
                    _error("此材料需要先允许提案审核", label + ".result")
                proposal_where = {"record_state": "proposal", "status": schema["proposal"]["pending"]}
                if any(where.get(key, expected) != expected for key, expected in proposal_where.items()):
                    _error("提案审核只接收待审核的新提案", label + ".where")
                where.update(proposal_where)
            else:
                _strings(result, label + ".result")
                if not result or not set(result) <= set(schema.get("status_values", ())):
                    _error("请选择材料已声明的交接结论", label + ".result")
                if where.get("record_state") == "void":
                    _error("已作废的材料不能提交交接结论", label + ".result")
                if where.get("record_state") == "proposal" and schema.get("proposal"):
                    workflow = schema["proposal"]
                    if (where.get("status", workflow["pending"]) != workflow["pending"]
                            or not set(result) <= {schema["initial_status"], *workflow["returned"]}):
                        _error("独立提案结论只接受待审核记录的通过或退回状态", label + ".result")
                    where.setdefault("status", workflow["pending"])
                if where.get("status") in result:
                    _error("触发时的状态不能同时用作交接结论", label + ".result")
        for key, wanted in where.items():
            _field_path(key, states[material], label + ".where")
            if isinstance(wanted, dict):
                _error(
                    "Trigger conditions use equality values and dotted field paths",
                    label + ".where." + key,
                )
            if key == "record_state":
                _choice(wanted, {"active", "void", "proposal"} if states[material].get("proposal") else {"active", "void"}, label + ".where.record_state")
            if key == "status" and wanted is not None:
                _choice(
                    wanted,
                    set(states[material].get("status_values", ())),
                    label + ".where.status",
                )
        targets = trigger["roles"]
        if not isinstance(targets, dict) or not targets:
            _error(
                "Trigger roles must be a nonempty role/count mapping", label + ".roles"
            )
        for role_id, count in targets.items():
            if role_id not in characters:
                _error("Unknown trigger role", label + ".roles")
            _count(count, label + ".roles." + role_id, 1)
            role = characters[role_id]
            if material not in role["permissions"].get("read", {}):
                _error(
                    "Triggered role must be allowed to read the source material",
                    label + ".roles." + role_id,
                )
            if "result" in trigger:
                grant = role["permissions"].get("write", {}).get(material, {})
                writable = writable_statuses(grant)
                outcomes = set(handoff_outcomes(states, trigger))
                if ("set_status" not in grant.get("actions", ())
                        or (writable is not None and not outcomes.intersection(writable))
                        or (grant.get("fields") is not None and "status" not in grant["fields"])):
                    _error("承办角色须能对本次材料提交至少一种交接结论", label + ".roles." + role_id)
                continue
            complete = role.get("task_completion", {})
            if complete and complete.get("material", material) == material:
                if not set(complete.get("values", complete.get("status_in", ()))).intersection(completion_values(complete, states[material])):
                    _error(
                        "Unknown bound-record completion status",
                        label + ".roles." + role_id,
                    )
    for role_id, role in characters.items():
        complete = role.get("task_completion", {})
        sources = [states[t["material"]] for t in triggers.values() if role_id in t["roles"] and "result" not in t]
        if sources and complete and not complete.get("material"):
            available = {status for state in sources for status in state.get("status_values", ())}
            if not set(complete["status_in"]) <= available:
                _error("Unknown bound-record completion status", role_id + ".task_completion")
    for flow_id, flow in flows.items():
        _object(
            flow,
            {"id", "name", "limits", "steps"},
            "flows." + flow_id,
            {"steps"},
        )
        if "name" in flow:
            if not isinstance(flow["name"], str):
                _error("Flow name must be nonempty text", flow_id + ".name")
            if not flow["name"].strip():
                flow.pop("name")
        if "limits" in flow:
            _limits(flow["limits"], flow_id + ".limits")
        if not isinstance(flow["steps"], list) or not flow["steps"]:
            _error("Flow must have steps", flow_id)
        previous = set()
        for index, step in enumerate(flow["steps"]):
            _object(
                step,
                {
                    "id",
                    "name",
                    "mode",
                    "goal_duration_seconds",
                    "prompt",
                    "session",
                    "limits",
                    "executor",
                    "model",
                    "reasoning_effort",
                    "tools",
                    "required_tools",
                    "permissions",
                    "instruction_assets",
                    "required_assets",
                    "reference_assets",
                    "input_from_step",
                    "state_input",
                    "output",
                    "task_ref_output",
                    "wait_for",
                    "output_material",
                },
                flow_id + ".steps",
                {"id"},
            )
            step.setdefault("mode", "single_round")
            step.setdefault("session", {"action": "new"})
            scheme_name(step["id"], flow_id + ".step.id")
            if "name" in step:
                if not isinstance(step["name"], str):
                    _error("Step name must be nonempty text", flow_id + ".step.name")
                if not step["name"].strip():
                    step.pop("name")
            if step["id"] in previous:
                _error("Duplicate step ID", flow_id)
            _choice(step["mode"], {"single_round", "goal"}, flow_id + ".step.mode")
            _goal_duration(step, flow_id + "." + step["id"])
            paths(step, flow_id + "." + step["id"])
            _session(
                step.get("session", {"action": "new"}), flow_id + ".session", previous
            )
            if (
                step.get("input_from_step") is not None
                and step["input_from_step"] not in previous
            ):
                _error("Input must reference a preceding step", flow_id)
            if (
                step.get("state_input") is not None
                and step["state_input"] != "selected_material_only"
            ):
                _error("Unknown state input mode", flow_id)
            if step.get("state_input") == "selected_material_only" and not step.get(
                "input_from_step"
            ):
                _error("Selected-material input needs a preceding selector", flow_id)
            if (
                step.get("state_input") == "selected_material_only"
                and step.get("session", {"action": "new"})["action"] != "new"
            ):
                _error(
                    "Selected-material input requires a fresh session so unrelated history cannot leak",
                    flow_id,
                )
            if "wait_for" in step:
                wait = step["wait_for"]
                label = f"{flow_id}.{step['id']}.wait_for"
                _object(wait, {"trigger", "join", "repeat_on", "finish_on", "required"}, label, {"trigger"})
                if "required" in wait:
                    _bool(wait["required"], label + ".required")
                scheme_name(wait["trigger"], label + ".trigger")
                rule = triggers.get(wait["trigger"])
                if not rule or not previous or step["mode"] != "single_round":
                    _error("等待反馈须位于提交步骤之后，使用单轮并选择已有触发规则", label)
                if flow["steps"][index - 1].get("wait_for") or step.get("state_input") == "selected_material_only":
                    _error("等待反馈须紧接普通提交步骤，使用本步获准的记录输入", label)
                schema = states[rule["material"]]
                if "join" in wait:
                    if rule.get("result") == "review":
                        _error("提案通过入库使用材料状态等待，无需独立结论的汇合规则", label + ".join")
                    join = wait["join"]
                    if isinstance(join, list):
                        _strings(join, label + ".join")
                        if not join or len(set(join)) != len(join) or not set(join) <= rule["roles"].keys():
                            _error("请选择不重复的承办角色", label + ".join")
                    else:
                        _choice(join, {"first", "majority"}, label + ".join")
                    if schema["kind"] not in {"list", "graph", "document", "text"}:
                        _error("独立结论等待需选择支持状态的普通科研材料", label + ".join")
                used = set()
                for branch in ("repeat_on", "finish_on"):
                    values = wait.get(branch, [])
                    if not isinstance(values, list):
                        _error("反馈条件须为列表", label)
                    for value in values:
                        if not isinstance(value, str) and not (isinstance(value, dict) and len(value) == 1):
                            _error("反馈条件须为状态或一个业务字段的取值", label)
                        field, expected = feedback_test(value)
                        if ("join" in wait or "result" in rule) and not isinstance(value, str):
                            _error("交接结论等待使用材料状态作为反馈条件", label)
                        allowed = schema.get("status_values", ()) if field == "status" else schema["domain_fields"].get(field.removeprefix("domain."), {}).get("enum", ())
                        if "result" in rule:
                            allowed = handoff_outcomes(states, rule)
                        if not isinstance(expected, str) or expected not in allowed or (field, expected) in used:
                            _error("请选择材料中有效且不重复的反馈条件", label)
                        used.add((field, expected))
                if not used:
                    _error("等待步骤至少需要一个唤醒状态", label)
            if "output" in step:
                _object(step["output"], {"fields"}, flow_id + ".output", {"fields"})
                _strings(step["output"]["fields"], flow_id + ".output.fields")
            if step.get("task_ref_output") and step["task_ref_output"] not in step.get(
                "output", {}
            ).get("fields", ()):
                _error("Task reference is absent from output fields", flow_id)
            if step.get("output_material") and step["output_material"] not in states:
                _error("Unknown output material", flow_id)
            if "permissions" in step:
                validate_permissions(
                    step["permissions"], states, flow_id + ".permissions"
                )
            selection = _tools_selection(
                step.get("tools", "all"), catalog, flow_id + ".tools"
            )
            _strings(step.get("required_tools", []), flow_id + ".required_tools")
            if not set(step.get("required_tools", ())).issubset(selection):
                _error("Required step tool not selected", flow_id)
            if "limits" in step:
                _limits(step["limits"], flow_id + ".limits")
            previous.add(step["id"])
    groups = deployment["instance_groups"]
    if not isinstance(groups, dict):
        _error("instance_groups must be a mapping", "deployment.instance_groups")
    for group_id, group in groups.items():
        scheme_name(group_id, "groups")
        _object(
            group,
            {
                "character",
                "count",
                "max_concurrent",
                "executor",
                "model",
                "reasoning_effort",
                "limits",
                "tools",
                "permissions",
                "execution",
                "prompt",
                "instruction_assets",
                "required_assets",
                "reference_assets",
                "capabilities",
                "claimable",
                "shared_folders",
            },
            "groups." + group_id,
            {"character"},
        )
        if group["character"] not in characters:
            _error("Unknown group character", group_id)
        role = characters[group["character"]]
        if "capabilities" in group:
            _capabilities(group["capabilities"], "groups." + group_id + ".capabilities")
            if "capabilities" in role and not set(group["capabilities"]).issubset(
                role["capabilities"]
            ):
                _error(
                    "Group capabilities exceed the character upper bound",
                    "groups." + group_id + ".capabilities",
                )
        if "claimable" in group:
            _bool(group["claimable"], "groups." + group_id + ".claimable")
        if "model" not in group:
            model = role.get("model", defaults.get("model"))
            if model is not None:
                group["model"] = model
        if "executor" not in group:
            executor = role.get("executor", defaults.get("executor"))
            if executor is None and len(raw["executors"]) == 1:
                executor = next(iter(raw["executors"]))
            if executor is not None:
                group["executor"] = executor
        quantities = {"count", "max_concurrent"}.intersection(group)
        if len(quantities) != 1:
            _error("Group requires exactly one of count or max_concurrent", group_id)
        quantity = next(iter(quantities))
        _count(group[quantity], group_id + "." + quantity, nullable=quantity == "max_concurrent")
        if (
            group_enabled(group)
            and role["placement"] == "master_only"
            and project["master_node_id"] != deployment["node_id"]
        ):
            _error(
                "This node cannot enable a master-only character",
                group_id,
                "placement_forbidden",
            )
        paths(group, group_id)
        if "limits" in group:
            _limits(group["limits"], group_id + ".limits")
        if "permissions" in group:
            group["permissions"] = validate_permissions(
                group["permissions"],
                states,
                group_id + ".permissions",
                role["permissions"],
            )
        if "execution" in group:
            _execution(group["execution"], group_id + ".execution", group_parameters=True)
        execution = {**role["execution"], **group.get("execution", {})}
        if "shared_folders" in group:
            folders = shared_workspace.validate_group_names(
                group["shared_folders"],
                deployment.get("shared_folders") or {},
                "groups." + group_id + ".shared_folders",
            )
            group["shared_folders"] = folders
            if folders:
                if execution.get("environment", "isolated") != "host":
                    _error(
                        "共享目录只适用于 execution.environment: host 的实例组",
                        "groups." + group_id + ".shared_folders",
                    )
                if not deployment.get("allow_host_environment"):
                    _error(
                        "启用共享目录需要 deployment.allow_host_environment: true",
                        "groups." + group_id + ".shared_folders",
                    )
        selected_flow = execution.get("flow") if execution["mode"] == "flow" else None
        if selected_flow and selected_flow not in flows:
            _error("Unknown selected flow", group_id)
        if execution["mode"] == "flow" and not selected_flow:
            _error("Flow mode needs a flow ID", group_id)
        upper = _tools_selection(role["tools"], catalog, role["id"] + ".tools")
        group_selection = _tools_selection(
            group.get("tools", "all"), catalog, group_id + ".tools"
        )
        if group.get("tools", "all") != "all" and not group_selection.issubset(upper):
            _error("Group tools exceed role upper bound", group_id)
        current = upper & group_selection
        steps = flows[selected_flow]["steps"] if selected_flow else [{}]
        for step in steps:
            child = _tools_selection(
                step.get("tools", "all"), catalog, group_id + ".step.tools"
            )
            if step.get("tools", "all") != "all" and not child.issubset(current):
                _error("Step tools exceed inherited choice", group_id)
            required = set(role["required_tools"]) | set(step.get("required_tools", ()))
            if not required.issubset(current & child):
                _error("Inherited selection excludes a required tool", group_id)
            if "permissions" in step:
                validate_permissions(
                    step["permissions"],
                    states,
                    group_id + ".step.permissions",
                    role["permissions"],
                )
            model = step.get("model", group.get("model", role.get("model")))
            if model is not None and (not isinstance(model, str) or not model.strip()):
                _error("Enabled execution needs a concrete model", group_id)
            if (
                model is not None
                and role.get("model_policy")
                and model
                not in raw["model_policies"][role["model_policy"]]["allowed_model_ids"]
            ):
                allowed = raw["model_policies"][role["model_policy"]]["allowed_model_ids"]
                choices = "、".join(item for item in allowed if item != "YOUR_MODEL_ID") or "暂无已绑定型号"
                raise ResearchError("model_forbidden", f"{group_id} 的角色策略不允许使用 {model}。可选模型：{choices}",
                                    {"path":group_id, "model_policy":role["model_policy"], "allowed_model_ids":allowed})
            executor = step.get("executor", group.get("executor", role.get("executor")))
            if (
                deployment["execution_source"] == "configured_executor"
                and group_enabled(group)
                and executor is not None
                and executor not in raw["executors"]
            ):
                _error("Enabled execution needs a known executor", group_id)
    if "completion" in project:
        completion = _object(
            project["completion"],
            {"material", "where", "writer_roles", "goal", "receipt"},
            "project.completion",
            {"material", "where", "writer_roles"},
        )
        if states.get(completion["material"], {}).get("scope") != "shared":
            _error("Project completion requires shared material", "project.completion")
        if not isinstance(completion["where"], dict) or not completion["where"]:
            _error(
                "Project completion requires a precise predicate", "project.completion"
            )
        for key in completion["where"]:
            _field_path(key, states[completion["material"]], "project.completion.where")
        _strings(completion["writer_roles"], "project.completion.writer_roles")
        if not completion["writer_roles"] or not set(
            completion["writer_roles"]
        ).issubset(characters):
            _error("Project completion needs known writers", "project.completion")
        if "goal" in completion:
            if goal_materials != [completion["goal"]] or completion["material"] == completion["goal"]:
                _error("结项需要一份项目目标和独立的验收材料", "project.completion.goal")
        if "receipt" in completion:
            receipt = _object(completion["receipt"], {"material", "where", "result_ref"},
                              "project.completion.receipt", {"material", "where", "result_ref"})
            scheme_name(receipt["material"], "project.completion.receipt.material")
            target = states.get(receipt["material"], {})
            if (not completion.get("goal") or target.get("scope") != "shared"
                    or receipt["material"] in {completion["goal"], completion["material"]}
                    or not isinstance(receipt["where"], dict) or not receipt["where"]):
                _error("结案回执需要独立的共享材料和匹配条件", "project.completion.receipt")
            for path in receipt["where"]:
                _field_path(path, target, "project.completion.receipt.where")
            path = receipt["result_ref"]
            if (not isinstance(path, str) or not path.startswith("domain.")
                    or target["domain_fields"].get(path[7:], {}).get("type") != "record_ref"):
                _error("回执须通过记录引用关联原验收结果", "project.completion.receipt.result_ref")
        for role_id in completion["writer_roles"]:
            if goal := completion.get("goal"):
                perms = characters[role_id]["permissions"]
                if completion["material"] not in perms.get("read", {}):
                    _error("结项角色需要读取原验收结果", "project.completion.goal")
                if receipt := completion.get("receipt"):
                    result_material = receipt["material"]
                    if (result_material not in perms.get("read", {})
                            or not set(perms.get("write", {}).get(result_material, {}).get("actions", ())) & {"set_status", "append", "update"}):
                        _error("结项角色需要读写最终结案回执", "project.completion.receipt")
                grant = perms.get("write", {}).get(goal, {})
                final_rules = grant.get("transitions", states[goal]["status_transitions"])
                if (goal not in perms.get("read", {}) or "set_status" not in grant.get("actions", [])
                        or "complete" not in grant.get("statuses", states[goal]["status_values"])
                        or not any(t["to"] == "complete" and any(role_id in states[goal]["phase_roles"][p] for p in t["from"])
                                   for t in final_rules)):
                    _error("结项角色需要在验收阶段获准读取目标并确认 complete", "project.completion.goal")
            if not set(
                characters[role_id]["permissions"]
                .get("write", {})
                .get(completion["material"], {})
                .get("actions", ())
            ) & {"append", "set_status", "update"}:
                _error(
                    "Completion writer lacks a corresponding write action",
                    "project.completion",
                )
    common_project = copy.deepcopy(project)
    common_project["limits"] = {
        key: value
        for key, value in common_project["limits"].items()
        if value is not None
    }
    common = {
        "project": common_project,
        "record_activity_version": 1,
        # Workbench presentation does not change the shared state contract.
        "states": {
            name: {k: v for k, v in schema.items() if k not in {"graph_links", "show_in_web"}}
            for name, schema in states.items()
        },
        "model_policies": raw["model_policies"],
        "triggers": raw["triggers"],
        "characters": {
            k: {
                key: copy.deepcopy(value)
                for key, value in v.items()
                if key in COMMON_ROLE_FIELDS
            }
            for k, v in characters.items()
        },
        "tools": {
            k: {
                key: value
                for key, value in v.items()
                if key not in {"documentation", "path"}
            }
            for k, v in tools.items()
        },
    }
    if raw.get("workflow"):
        # Routing maps, watchers and dispatch modes are shared policy too.
        common["workflow"] = copy.deepcopy(raw["workflow"])
    if raw.get("tasks"):
        # Task type contracts, stages, dispatch policy and priority defaults are
        # shared policy too.
        common["tasks"] = copy.deepcopy(raw["tasks"])
    # Peers that still enforce edge whitelists must not sign a free-status policy.
    result_rules = {step["wait_for"]["trigger"] for flow in flows.values()
                    for step in flow["steps"] if "join" in step.get("wait_for", {})}
    for trigger_id, rule in triggers.items():
        if "result" not in rule:
            continue
        label = "triggers." + trigger_id + ".result"
        many = sum(rule["roles"].values()) > 1
        if rule["result"] == "review":
            if many:
                _error("提案的正式入库决议需指定一个核验席位", label)
        elif many:
            result_rules.add(trigger_id)
        elif rule["where"].get("record_state") == "proposal" and trigger_id not in result_rules:
            _error("单席提案审核使用 result: review", label)
    if result_rules:
        common["task_result_rules"] = sorted(result_rules)
    if any(s.get("status_values") and not uses_status_transitions(s) for s in states.values()):
        common["ordinary_status_policy"] = "role_destinations"
    # Removing an explicit default must not look like a shared-policy change.
    if "name" in raw:
        common["name"] = raw["name"]
    # Keep empty permission layers and material grants: those carry ACL meaning.
    for role in common["characters"].values():
        for grants in role["permissions"].values():
            for grant in grants.values():
                if grant.get("records") == "all":
                    grant.pop("records")
                if grant.get("allow_export") is False:
                    grant.pop("allow_export")
    version = digest({name: digest(content) for name, content in sorted(files.items())})
    # Reference identities in already-published projects stay attached to their
    # records. Legacy display labels remain available in source_document().
    for catalog in (states, characters, flows):
        for key, entry in catalog.items():
            entry["name"] = key
    for flow in flows.values():
        for step in flow["steps"]:
            if "name" in step:
                step["name"] = step["id"]
    config = ProjectConfig(
        root,
        freeze(raw),
        freeze(characters),
        freeze(states),
        freeze(flows),
        freeze(tools),
        version,
        digest(common),
        freeze(files),
        freeze(common),
        topic.get("problem", ""),
        freeze(ref or {}),
    )
    if baseline is not None:
        validate_update(baseline, config)
    return config


def validate_runtime_group_edit(old: ProjectConfig, new: ProjectConfig):
    """The live editor allows local parameters and removal of old structural overrides."""
    structural = ("mode", "flow", "session")
    for group_id, group in new.groups.items():
        role = new.characters[group["character"]]
        execution = group.get("execution", {})
        previous_group = old.groups.get(group_id, {})
        previous = previous_group.get("execution", {}) if previous_group.get("character") == group["character"] else {}
        for key in structural:
            if key in execution and execution[key] != previous.get(key):
                raise ResearchError(
                    "group_execution_override", "运行模式、流程和会话由角色配置。可保留原有覆盖，或恢复角色设定。",
                    {"path": f"deployment.instance_groups.{group_id}.execution.{key}"},
                )
        duration = execution.get("goal_duration_seconds")
        if (duration is not None and duration != previous.get("goal_duration_seconds")
                and execution.get("mode", role["execution"]["mode"]) != "goal"):
            raise ResearchError(
                "group_goal_duration", "仅在 Goal 模式下可调整实例组的 Goal 时长。",
                {"path": f"deployment.instance_groups.{group_id}.execution.goal_duration_seconds"},
            )


def validate_update(old: ProjectConfig, new: ProjectConfig, allow_common=False):
    """Validate a candidate before atomically replacing the effective snapshot."""
    if (
        old.project_id != new.project_id
        or old.node_id != new.node_id
        or old.project["participation"] != new.project["participation"]
    ):
        raise ResearchError(
            "identity_change",
            "Project/node identity and participation cannot be hot-replaced",
        )
    if any(x.startswith("script:") for x in old.deployment.get("extensions", [])):
        from cordate.tools.project_scripts import snapshot_digest

        if snapshot_digest(old) != snapshot_digest(new):
            raise ResearchError(
                "restart_required",
                "This project has a running protocol extension; script bundle changes take effect on project restart",
                {"field": "tools/scripts"},
            )
    if not allow_common and old.common_version != new.common_version:
        raise ResearchError(
            "common_config_change",
            "Local edits cannot change the published common constraints",
        )
    for name, previous in old.states.items():
        replacement = new.states.get(name)
        if replacement is None:
            raise ResearchError(
                "state_incompatible",
                "Existing material cannot be silently removed",
                {"material": name},
            )
        for key in ("kind", "scope", "folder", "directory"):
            if previous.get(key) != replacement.get(key):
                raise ResearchError(
                    "state_incompatible",
                    "Existing material requires an explicit migration",
                    {"material": name, "field": key},
                )
        for key, definition in previous["domain_fields"].items():
            candidate = replacement["domain_fields"].get(key)
            if candidate is None or {
                k: v for k, v in definition.items() if k != "description"
            } != {k: v for k, v in candidate.items() if k != "description"}:
                raise ResearchError(
                    "state_incompatible",
                    "An existing domain field cannot change without migration",
                    {"material": name, "field": key},
                )
        for key, definition in replacement["domain_fields"].items():
            if key not in previous["domain_fields"] and definition.get("required"):
                raise ResearchError(
                    "state_incompatible",
                    "New fields must be optional for existing records",
                    {"material": name, "field": key},
                )
        if not set(previous.get("status_values", ())).issubset(
            replacement.get("status_values", ())
        ):
            raise ResearchError(
                "state_incompatible",
                "Existing scientific statuses cannot be removed",
                {"material": name},
            )


def common_fingerprint(config: ProjectConfig) -> str:
    return config.common_version


class ConfigManager:
    """Small atomic pointer; the caller applies it only at its control boundary."""

    def __init__(self, config):
        self._current = config
        self._lock = threading.RLock()
        self.last_error = None

    @property
    def current(self):
        with self._lock:
            return self._current

    def reload(self, path=None, *, allow_common=False):
        with self._lock:
            try:
                candidate = load_project(path or self._current.root)
                validate_update(self._current, candidate, allow_common=allow_common)
            except ResearchError as exc:
                self.last_error = exc.to_dict()
                raise
            self._current = candidate
            self.last_error = None
            return candidate
