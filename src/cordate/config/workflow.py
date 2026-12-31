"""Compile the optional authored ``workflow`` layer into native configuration.

An author writes task-first tickets, handoff-first cards and watchers in
``agents.yaml``; this module validates that layer and extends the normalized
runtime view with the material, dispatch triggers, role grants and project
completion the kernel already understands. Authored files and their hashes are
never touched, so ``source_document()`` still returns exactly what was written.
"""

from __future__ import annotations

from cordate.errors import ResearchError

DEFAULT_MATERIAL = "tasks"
RESERVED_STATUSES = ("pending", "cancelled")
CLAIM_MODES = ("active", "passive")
WORKFLOW_FIELDS = ("material", "tasks", "watchers")
TASK_FIELDS = ("assignee", "subject", "outcomes", "on_result", "claim", "max_claims")
WATCHER_FIELDS = ("material", "where", "open")
# The ticket fields an assignee needs to read its own bound ticket.
TICKET_READ_FIELDS = (
    "id",
    "record_state",
    "status",
    "status_note",
    "domain.kind",
    "domain.subject",
    "domain.subject_revision",
    "domain.summary",
    "domain.parent",
    "domain.dispatch_mode",
    "domain.max_claims",
)


def _error(message, path):
    raise ResearchError("config_invalid", message, {"path": path})


def _loader():
    """Load the loader lazily: it imports this module while compiling."""
    from . import loader

    return loader


def _object(value, allowed, path, required=()):
    if not isinstance(value, dict):
        _error("Expected an object", path)
    unknown = set(value) - set(allowed)
    if unknown:
        _error("Unknown fields: " + ", ".join(sorted(unknown)), path)
    missing = set(required) - set(value)
    if missing:
        _error("Missing fields: " + ", ".join(sorted(missing)), path)
    return value


def _name(value, path):
    if not isinstance(value, str) or not _loader().SCHEME_NAME.fullmatch(value):
        _error(
            "标识须以英文字母或数字开头，只可包含英文字母、数字、下划线、点和短横线，最长 128 个字符",
            path,
        )
    return value


def _shared(state):
    """Authored materials default to the project-shared scope."""
    return (state.get("scope") or "shared") == "shared"


def _domain_fields(state):
    fields = state.get("domain_fields")
    return fields if isinstance(fields, dict) else {}


def _statuses(state):
    values = state.get("status_values")
    return values if isinstance(values, list) else ()


def _field_path(value, state, path):
    """Mirror the loader's field-path rule so both layers accept the same paths."""
    if not isinstance(value, str) or not value or any(not part for part in value.split(".")):
        _error("无效的记录字段路径", path)
    root = value.split(".")[0]
    if root not in _loader().CORE_FIELDS or (
        root == "domain" and "." in value and value.split(".")[1] not in _domain_fields(state)
    ):
        _error("未知的记录字段路径", path)


def _task(definition, path, states, characters):
    _object(definition, TASK_FIELDS, path, ("assignee",))
    assignee = definition["assignee"]
    if not isinstance(assignee, str) or assignee not in characters:
        _error("承办角色必须是已存在的角色", path + ".assignee")
    subject = definition.get("subject")
    if subject is not None:
        if not isinstance(subject, str) or subject not in states:
            _error("工单针对的材料必须是已有材料", path + ".subject")
        if not _shared(states[subject]):
            _error("工单只能针对项目共享材料", path + ".subject")
    outcomes = definition.get("outcomes", ["done"])
    if (
        not isinstance(outcomes, list)
        or not outcomes
        or any(not isinstance(item, str) or not item for item in outcomes)
    ):
        _error("结论须为非空的字符串列表", path + ".outcomes")
    if len(set(outcomes)) != len(outcomes):
        _error("结论不能重复", path + ".outcomes")
    if any(item in RESERVED_STATUSES for item in outcomes):
        _error("结论不能使用保留状态 pending 或 cancelled", path + ".outcomes")
    on_result = definition.get("on_result", {})
    if not isinstance(on_result, dict):
        _error("结论去向须为映射", path + ".on_result")
    for outcome in on_result:
        if outcome not in outcomes:
            _error("结论去向只能写本类型已声明的结论", path + ".on_result." + str(outcome))
    claim = definition.get("claim", "active")
    if not isinstance(claim, str) or claim not in CLAIM_MODES:
        _error("派工方式只能是 active 或 passive", path + ".claim")
    max_claims = definition.get("max_claims")
    if "max_claims" in definition:
        if claim != "passive":
            _error("认领上限只适用于 claim: passive 的工单", path + ".max_claims")
        if type(max_claims) is not int or max_claims < 0:
            _error("认领上限须为非负整数", path + ".max_claims")
    return {
        "assignee": assignee,
        "subject": subject,
        "outcomes": list(outcomes),
        "on_result": dict(on_result),
        "claim": claim,
        "max_claims": max_claims if "max_claims" in definition else None,
    }


def _watchers(declared, states, tasks):
    if declared is None:
        return {}
    if not isinstance(declared, dict):
        _error("Expected an object", "workflow.watchers")
    watchers = {}
    for watcher_id, rule in declared.items():
        path = "workflow.watchers." + str(watcher_id)
        _name(watcher_id, path)
        _object(rule, WATCHER_FIELDS, path, ("material", "open"))
        material = rule["material"]
        if not isinstance(material, str) or material not in states:
            _error("值守规则须指定一份已有材料", path + ".material")
        if not _shared(states[material]):
            _error("值守规则只能监听项目共享材料", path + ".material")
        where = rule.get("where", {})
        if not isinstance(where, dict):
            _error("值守条件须为等值映射", path + ".where")
        for key, wanted in where.items():
            field_path = path + ".where." + str(key)
            _field_path(key, states[material], field_path)
            if isinstance(wanted, dict):
                _error("值守条件只比较字段的具体值，不接受运算符对象", field_path)
            if key == "status" and wanted is not None and wanted not in _statuses(states[material]):
                _error("值守条件使用了材料未声明的状态", field_path)
        target = rule["open"]
        if not isinstance(target, str) or target not in tasks:
            _error("值守规则须指定已声明的工单类型", path + ".open")
        subject = tasks[target]["subject"]
        if subject is not None and subject != material:
            _error("值守开出的工单类型所针对的材料必须与监听材料一致", path + ".open")
        watchers[watcher_id] = {"material": material, "where": dict(where), "open": target}
    return watchers


def _ticket_fields(kinds):
    return {
        "kind": {
            "type": "string",
            "required": True,
            "enum": list(kinds),
            "description": "工单类型。",
        },
        "subject": {
            "type": "record_ref",
            "description": "工单针对的记录。",
        },
        "subject_revision": {
            "type": "integer",
            "description": "创建工单时所针对记录的版本。",
        },
        "summary": {
            "type": "string",
            "description": "交接说明或上一张工单的结论理由。",
        },
        "parent": {
            "type": "record_ref",
            "description": "产生本工单的上一张工单。",
        },
        "dispatch_mode": {
            "type": "string",
            "enum": ["active_trigger", "passive_claim"],
            "description": "派工方式：active_trigger 直接派给承办角色，passive_claim 进入待认领池。",
        },
        "max_claims": {
            "type": "integer",
            "minimum": 0,
            "description": "同一工单同时有效的认领上限，仅待认领池使用。",
        },
    }


def compile_workflow(raw, states, characters):
    """Validate an authored ``workflow`` and compile it into the runtime view.

    Returns the normalized metadata, also written back to ``raw["workflow"]``,
    or ``None`` when the project authors no workflow. Only the parsed runtime
    dictionaries are extended; authored files keep their own bytes and hashes.
    """
    spec = raw.get("workflow")
    if spec is None:
        return None
    _object(spec, WORKFLOW_FIELDS, "workflow")
    triggers = raw.get("triggers")
    if triggers is None:
        triggers = raw["triggers"] = {}
    if not isinstance(triggers, dict):
        _error("triggers must map rule IDs to rules", "triggers")
    project = raw.get("project")
    if not isinstance(project, dict):
        _error("Expected an object", "project")
    declared = spec.get("tasks")
    if not isinstance(declared, dict) or not declared:
        _error("workflow 至少需要声明一种工单类型", "workflow.tasks")
    material = spec.get("material", DEFAULT_MATERIAL)
    _name(material, "workflow.material")
    if material in states:
        _error("工单材料名不能与已有材料重名", "workflow.material")

    tasks = {}
    for kind, definition in declared.items():
        path = "workflow.tasks." + str(kind)
        _name(kind, path)
        if kind in triggers:
            _error("工单类型名不能与已有触发规则重名", path)
        tasks[kind] = _task(definition, path, states, characters)
    finish = None
    for kind, task in tasks.items():
        for outcome, target in task["on_result"].items():
            path = "workflow.tasks." + kind + ".on_result." + outcome
            if not isinstance(target, str) or (
                target not in ("finish", "wait") and target not in tasks
            ):
                _error("结论去向必须是已声明的工单类型、finish 或 wait", path)
            if target != "finish":
                continue
            if finish is not None:
                _error("全配置最多只能有一个 finish 结论", path)
            if "completion" in project:
                _error("已有 project.completion 时不能再声明 finish 结论", path)
            finish = (kind, outcome)
    watchers = _watchers(spec.get("watchers"), states, tasks)

    outcomes = list(
        dict.fromkeys(item for task in tasks.values() for item in task["outcomes"])
    )
    states[material] = {
        "id": material,
        "name": material,
        "kind": "list",
        "scope": "shared",
        "initial_status": "pending",
        "status_values": ["pending", "cancelled", *outcomes],
        "domain_fields": _ticket_fields(tasks),
    }
    for kind, task in tasks.items():
        triggers[kind] = {
            "material": material,
            "where": {"domain.kind": kind, "status": "pending"},
            "roles": {task["assignee"]: 1},
            "result": list(task["outcomes"]),
        }
    if finish is not None:
        kind, outcome = finish
        project["completion"] = {
            "material": material,
            "where": {"domain.kind": kind, "status": outcome},
            "writer_roles": [tasks[kind]["assignee"]],
        }
    workflow = {"material": material, "tasks": tasks, "watchers": watchers}
    raw["workflow"] = workflow
    return workflow


def grant_workflow_permissions(workflow, characters, states):
    """Give every assignee the ticket-material grants its own tickets need.

    Only the role layer is extended, and only where the role has not already
    declared a grant for the ticket material. Group and step layers stay
    authored restrictions, so a layer that must reach the ticket material has
    to name it. ``characters[*]["permissions"]`` must already be normalized to
    the ``{read, write, propose}`` structure the loader produces.
    """
    material = task_material(workflow)
    declared = workflow.get("tasks") if isinstance(workflow, dict) else None
    if material is None or not isinstance(declared, dict):
        return
    if isinstance(states, dict) and material not in states:
        return
    roles = {}
    for definition in declared.values():
        if not isinstance(definition, dict) or not isinstance(definition.get("assignee"), str):
            continue
        entry = roles.setdefault(definition["assignee"], {"outcomes": [], "passive": False})
        outcomes = definition.get("outcomes")
        if isinstance(outcomes, list):
            entry["outcomes"].extend(item for item in outcomes if isinstance(item, str))
        entry["passive"] = entry["passive"] or definition.get("claim") == "passive"
    for role_id, entry in roles.items():
        role = characters.get(role_id) if isinstance(characters, dict) else None
        if not isinstance(role, dict):
            continue
        permissions = role.get("permissions")
        if not isinstance(permissions, dict):
            permissions = role["permissions"] = {}
        read = permissions.get("read")
        if not isinstance(read, dict):
            read = permissions["read"] = {}
        if material not in read:
            read[material] = {
                # A claim pool is only visible when the whole material can be listed.
                "records": "all" if entry["passive"] else "bound_record",
                "fields": list(TICKET_READ_FIELDS),
            }
        write = permissions.get("write")
        if not isinstance(write, dict):
            write = permissions["write"] = {}
        if material not in write:
            write[material] = {
                "records": "bound_record",
                "actions": ["set_status"],
                "statuses": sorted(set(entry["outcomes"])),
            }


def task_definition(workflow, kind):
    """Return the normalized definition of one ticket type, or None."""
    tasks = workflow.get("tasks") if isinstance(workflow, dict) else None
    definition = tasks.get(kind) if isinstance(tasks, dict) and isinstance(kind, str) else None
    return definition if isinstance(definition, dict) else None


def watcher_rules(workflow):
    """Return the watcher rules as ``(id, rule)`` pairs in declaration order."""
    watchers = workflow.get("watchers") if isinstance(workflow, dict) else None
    if not isinstance(watchers, dict):
        return ()
    return tuple(
        (watcher_id, rule)
        for watcher_id, rule in watchers.items()
        if isinstance(rule, dict)
    )


def task_material(workflow):
    """Return the generated ticket material name, or None."""
    material = workflow.get("material") if isinstance(workflow, dict) else None
    return material if isinstance(material, str) else None
