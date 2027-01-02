"""Compile the optional task-centric ``tasks`` layer into native configuration.

The authored ``tasks`` block declares flat, single-point task types with finite
business stages, lifecycle states, priorities and dispatch policy.  It compiles
to one shared list material plus role grants; it deliberately compiles no
triggers, no watchers and no project completion rule.  Task lifecycle changes
are performed only through the dedicated task state actions in
``cordate.state.tasks``.
"""

from __future__ import annotations

import copy

from cordate.errors import ResearchError

from .workflow import (
    _contract,
    _error,
    _name,
    _object,
    _text,
)

DEFAULT_MATERIAL = "tasks"
SINGLE_STAGE = "default"
LIFECYCLE_STATUSES = (
    "pending",
    "claimed",
    "active",
    "waiting",
    "suspended",
    "completed",
    "failed",
    "cancelled",
)
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
PRIORITIES = ("P0", "P1", "P2", "P3")
DEFAULT_PRIORITY = "P2"
DISPATCH_MODES = ("dedicated", "assigned", "claimed")
DEFAULT_DISPATCH = "dedicated"

TASKS_FIELDS = ("material", "types")
TYPE_FIELDS = (
    "title",
    "description",
    "guide",
    "assignee",
    "dispatch",
    "preemptible",
    "initial_priority",
    "create_roles",
    "input",
    "result",
    "outcomes",
    "stages",
)
STAGE_FIELDS = (
    "title",
    "description",
    "guide",
    "assignee",
    "dispatch",
    "preemptible",
    "priority",
    "result",
    "outcomes",
)
ROUTE_FIELDS = (
    "next",
    "complete",
    "wait",
    "transfer",
    "priority",
    "require_evidence",
    "evidence_must_be_written",
    "require_reason",
)
ROUTE_DESTINATIONS = ("next", "complete", "wait", "transfer")
TRANSFER_FIELDS = ("role", "dispatch", "stage")
DEFAULT_OUTCOMES = {"done": {"complete": "done"}}


def _bool(value, path):
    if type(value) is not bool:
        _error("Expected boolean", path)
    return value


def _priority(value, path):
    if not isinstance(value, str) or value not in PRIORITIES:
        _error("优先级只能是 P0、P1、P2、P3", path)
    return value


def _role(value, characters, path):
    if not isinstance(value, str) or value not in characters:
        _error("角色必须是已定义的角色", path)
    return value


def _dispatch(value, path):
    if not isinstance(value, str) or value not in DISPATCH_MODES:
        _error("派发方式只能是 dedicated、assigned 或 claimed", path)
    return value


def _outcome_name(value, path):
    if not isinstance(value, str) or not value.strip():
        _error("结论名须为非空字符串", path)
    return value


def _route(route, path, stages, characters):
    if not isinstance(route, dict):
        _error("结论去向须为对象", path)
    _object(route, ROUTE_FIELDS, path)
    destinations = [key for key in ROUTE_DESTINATIONS if key in route]
    if len(destinations) != 1:
        _error("结论去向必须且只能声明 next、complete、wait、transfer 之一", path)
    destination = destinations[0]
    normalized = {}
    if destination == "next":
        target = route["next"]
        if not isinstance(target, str) or target not in stages:
            _error("next 必须指向本任务类型已声明的阶段", path + ".next")
        normalized["next"] = target
    elif destination == "complete":
        final = _outcome_name(route["complete"], path + ".complete")
        normalized["complete"] = final
    elif destination == "wait":
        value = route["wait"]
        if value is True:
            normalized["wait"] = True
        elif isinstance(value, str) and value.strip():
            normalized["wait"] = value
        else:
            _error("wait 须为 true 或非空原因字符串", path + ".wait")
    else:
        transfer = route["transfer"]
        if not isinstance(transfer, dict):
            _error("transfer 须为对象", path + ".transfer")
        _object(transfer, TRANSFER_FIELDS, path + ".transfer")
        if not transfer:
            _error("transfer 至少需要 role、dispatch、stage 之一", path + ".transfer")
        mapped = {}
        if "role" in transfer:
            mapped["role"] = _role(
                transfer["role"], characters, path + ".transfer.role"
            )
        if "dispatch" in transfer:
            mapped["dispatch"] = _dispatch(
                transfer["dispatch"], path + ".transfer.dispatch"
            )
        if "stage" in transfer:
            target = transfer["stage"]
            if not isinstance(target, str) or target not in stages:
                _error(
                    "transfer.stage 必须指向本任务类型已声明的阶段",
                    path + ".transfer.stage",
                )
            mapped["stage"] = target
        normalized["transfer"] = mapped
    if "priority" in route:
        normalized["priority"] = _priority(route["priority"], path + ".priority")
    for flag in ("require_evidence", "evidence_must_be_written", "require_reason"):
        if flag in route:
            normalized[flag] = _bool(route[flag], path + "." + flag)
    return normalized


def _outcomes(declared, path, stages, characters):
    if not isinstance(declared, dict) or not declared:
        _error("阶段至少需要一个 outcome", path)
    normalized = {}
    for outcome, route in declared.items():
        outcome_path = path + "." + str(outcome)
        name = _outcome_name(outcome, outcome_path)
        normalized[name] = _route(route, outcome_path, stages, characters)
    return normalized


def _normalize_stage(
    declared,
    path,
    *,
    states,
    characters,
    default_assignee,
    default_dispatch,
    default_preemptible,
    require_outcomes,
    default_outcomes=None,
):
    if not isinstance(declared, dict):
        _error("阶段须为对象", path)
    _object(declared, STAGE_FIELDS, path, ("outcomes",) if require_outcomes else ())
    stage = {}
    for key in ("title", "description", "guide"):
        if key in declared:
            stage[key] = _text(
                declared[key],
                path + "." + key,
                max_length=240 if key == "title" else None,
            )
    stage["assignee"] = _role(
        declared.get("assignee", default_assignee),
        characters,
        path + ".assignee",
    )
    stage["dispatch"] = _dispatch(
        declared.get("dispatch", default_dispatch), path + ".dispatch"
    )
    stage["preemptible"] = _bool(
        declared.get("preemptible", default_preemptible), path + ".preemptible"
    )
    if "priority" in declared:
        stage["priority"] = _priority(declared["priority"], path + ".priority")
    if declared.get("result") is not None:
        stage["result"] = _contract(
            declared["result"],
            path + ".result",
            states,
            allow_pin=False,
            allow_subject=False,
        )
    if "outcomes" in declared:
        raw_outcomes = declared["outcomes"]
    elif default_outcomes is not None:
        raw_outcomes = copy.deepcopy(default_outcomes)
    else:
        raw_outcomes = None
    stage["_raw_outcomes"] = raw_outcomes
    return stage


def _check_reachable_complete(type_def, path):
    stages = type_def["stages"]
    start = type_def["initial_stage"]
    seen = set()
    stack = [start]
    while stack:
        stage_id = stack.pop()
        if stage_id in seen:
            continue
        seen.add(stage_id)
        stage = stages[stage_id]
        for route in stage["outcomes"].values():
            if "complete" in route:
                return
            if "next" in route:
                stack.append(route["next"])
            elif "transfer" in route and "stage" in route["transfer"]:
                stack.append(route["transfer"]["stage"])
    _error("任务类型必须能从初始阶段到达 complete 终态", path)


def _normalize_type(declared, path, states, characters):
    _object(declared, TYPE_FIELDS, path, ("assignee",))
    assignee = _role(declared["assignee"], characters, path + ".assignee")
    dispatch = _dispatch(declared.get("dispatch", DEFAULT_DISPATCH), path + ".dispatch")
    preemptible = _bool(declared.get("preemptible", True), path + ".preemptible")
    initial_priority = _priority(
        declared.get("initial_priority", DEFAULT_PRIORITY),
        path + ".initial_priority",
    )
    create_roles = declared.get("create_roles", [])
    if not isinstance(create_roles, list):
        _error("create_roles 须为角色列表", path + ".create_roles")
    normalized_roles = []
    for index, role in enumerate(create_roles):
        normalized_roles.append(
            _role(role, characters, path + ".create_roles." + str(index))
        )
    if len(set(normalized_roles)) != len(normalized_roles):
        _error("create_roles 不能重复", path + ".create_roles")
    input_contract = None
    if declared.get("input") is not None:
        input_contract = _contract(
            declared["input"],
            path + ".input",
            states,
            allow_pin=True,
            allow_subject=False,
        )
    has_stages = declared.get("stages") is not None
    if has_stages and ("result" in declared or "outcomes" in declared):
        _error(
            "声明 stages 时不能在类型级同时声明 result 或 outcomes",
            path,
        )
    if has_stages:
        raw_stages = declared["stages"]
        if not isinstance(raw_stages, dict) or not raw_stages:
            _error("stages 至少需要声明一个阶段", path + ".stages")
        stage_ids = []
        for stage_id in raw_stages:
            stage_path = path + ".stages." + str(stage_id)
            _name(stage_id, stage_path)
            stage_ids.append(stage_id)
        if len(set(stage_ids)) != len(stage_ids):
            _error("阶段标识不能重复", path + ".stages")
        stages = {}
        for stage_id in stage_ids:
            stage_path = path + ".stages." + str(stage_id)
            stages[stage_id] = _normalize_stage(
                raw_stages[stage_id],
                stage_path,
                states=states,
                characters=characters,
                default_assignee=assignee,
                default_dispatch=dispatch,
                default_preemptible=preemptible,
                require_outcomes=True,
            )
        initial_stage = stage_ids[0]
    else:
        stage = _normalize_stage(
            {
                key: value
                for key, value in declared.items()
                if key in {"title", "description", "guide", "result", "outcomes"}
            },
            path + ".stages." + SINGLE_STAGE,
            states=states,
            characters=characters,
            default_assignee=assignee,
            default_dispatch=dispatch,
            default_preemptible=preemptible,
            require_outcomes=False,
            default_outcomes=DEFAULT_OUTCOMES,
        )
        # A single-stage shorthand keeps the type-level title/description/guide
        # on the type itself rather than duplicating them onto the implicit stage.
        for key in ("title", "description", "guide"):
            stage.pop(key, None)
        stages = {SINGLE_STAGE: stage}
        initial_stage = SINGLE_STAGE
    stage_ids = set(stages)
    for stage_id, stage in stages.items():
        raw_outcomes = stage.pop("_raw_outcomes")
        stage["outcomes"] = _outcomes(
            raw_outcomes,
            path + ".stages." + stage_id + ".outcomes",
            stage_ids,
            characters,
        )
    normalized = {
        "assignee": assignee,
        "dispatch": dispatch,
        "preemptible": preemptible,
        "initial_priority": initial_priority,
        "create_roles": list(normalized_roles),
    }
    for key in ("title", "description", "guide"):
        if key in declared:
            normalized[key] = _text(
                declared[key],
                path + "." + key,
                max_length=240 if key == "title" else None,
            )
    if input_contract is not None:
        normalized["input"] = input_contract
    normalized["initial_stage"] = initial_stage
    normalized["stages"] = stages
    _check_reachable_complete(normalized, path + ".stages")
    return normalized


def _domain_fields(types, roles):
    return {
        "kind": {
            "type": "string",
            "required": True,
            "enum": list(types),
            "description": "任务类型。",
        },
        "stage": {
            "type": "string",
            "required": True,
            "description": "任务当前业务阶段。",
        },
        "stage_attempt": {
            "type": "integer",
            "minimum": 1,
            "description": "当前阶段第几次尝试。",
        },
        "priority": {
            "type": "string",
            "required": True,
            "enum": list(PRIORITIES),
            "description": "任务当前优先级，P0 最高。",
        },
        "priority_history": {
            "type": "array",
            "items": "object",
            "description": "优先级变更历史。",
        },
        "stage_results": {
            "type": "array",
            "items": "object",
            "description": "各阶段提交的结果与流转历史。",
        },
        "outcome": {
            "type": "string",
            "description": "任务完成时的最终业务结论。",
        },
        "waiting_reason": {
            "type": "string",
            "description": "任务处于 waiting 时的等待原因。",
        },
        "assignee": {
            "type": "string",
            "required": True,
            "enum": roles,
            "description": "任务当前承接角色。",
        },
        "dispatch": {
            "type": "string",
            "required": True,
            "enum": list(DISPATCH_MODES),
            "description": "任务派发方式。",
        },
        "preemptible": {
            "type": "boolean",
            "description": "是否允许被更高优先级任务抢占。",
        },
        "target": {
            "type": "string",
            "description": "任务目标的文字标识或说明。",
        },
        "input": {
            "type": "object",
            "description": "创建任务时按类型 input 契约校验后的输入。",
        },
        "pins": {
            "type": "object",
            "description": "输入中 pin: true 的记录引用钉住版本。",
        },
    }


def _collect_roles(types):
    roles = []
    for type_def in types.values():
        roles.append(type_def["assignee"])
        for stage in type_def["stages"].values():
            roles.append(stage["assignee"])
            for route in stage["outcomes"].values():
                transfer = route.get("transfer")
                if isinstance(transfer, dict) and isinstance(transfer.get("role"), str):
                    roles.append(transfer["role"])
    return list(dict.fromkeys(roles))


def compile_tasks(raw, states, characters):
    """Validate an authored ``tasks`` block and compile it into native config.

    Returns the normalized metadata (also written to ``raw["tasks"]``), or
    ``None`` when the project authors no task system.
    """
    spec = raw.get("tasks")
    if spec is None:
        return None
    if not isinstance(spec, dict):
        _error("Expected an object", "tasks")
    _object(spec, TASKS_FIELDS, "tasks")
    declared = spec.get("types")
    if not isinstance(declared, dict) or not declared:
        _error("tasks 至少需要声明一种任务类型", "tasks.types")
    material = spec.get("material", DEFAULT_MATERIAL)
    _name(material, "tasks.material")
    if material in states:
        _error(
            "任务材料名不能与已有材料或旧 workflow 生成的工单材料重名",
            "tasks.material",
        )
    normalized_types = {}
    for kind, definition in declared.items():
        path = "tasks.types." + str(kind)
        _name(kind, path)
        normalized_types[kind] = _normalize_type(
            definition, path, states, characters
        )
    roles = _collect_roles(normalized_types)
    states[material] = {
        "id": material,
        "name": material,
        "kind": "list",
        "scope": "shared",
        "initial_status": "pending",
        "status_values": list(LIFECYCLE_STATUSES),
        "domain_fields": _domain_fields(normalized_types, roles),
    }
    normalized = {"material": material, "types": normalized_types}
    raw["tasks"] = normalized
    return normalized


def grant_task_permissions(tasks, characters, states):
    """Extend role grants for the generated task material without overriding.

    Assignees may read their bound task and write its stage submission; creators
    may read their own authored task (or a bound one) and append new tasks.
    Lifecycle priority/management actions deliberately require an explicit
    ``write.update`` grant and are never auto-granted.
    """
    if not isinstance(tasks, dict):
        return
    material = tasks.get("material")
    types = tasks.get("types")
    if not isinstance(material, str) or not isinstance(types, dict):
        return
    if isinstance(states, dict) and material not in states:
        return
    assignees = set()
    creators = set()
    for type_def in types.values():
        if not isinstance(type_def, dict):
            continue
        if isinstance(type_def.get("assignee"), str):
            assignees.add(type_def["assignee"])
        for role in type_def.get("create_roles") or ():
            if isinstance(role, str):
                creators.add(role)
        stages = type_def.get("stages")
        if not isinstance(stages, dict):
            continue
        for stage in stages.values():
            if not isinstance(stage, dict):
                continue
            if isinstance(stage.get("assignee"), str):
                assignees.add(stage["assignee"])
            for route in (stage.get("outcomes") or {}).values():
                transfer = route.get("transfer") if isinstance(route, dict) else None
                if isinstance(transfer, dict) and isinstance(transfer.get("role"), str):
                    assignees.add(transfer["role"])
    for role_id in sorted(assignees | creators):
        role = characters.get(role_id) if isinstance(characters, dict) else None
        if not isinstance(role, dict):
            continue
        permissions = role.setdefault("permissions", {})
        read = permissions.setdefault("read", {})
        write = permissions.setdefault("write", {})
        is_assignee = role_id in assignees
        is_creator = role_id in creators
        if material not in read:
            read[material] = {
                "records": "own_or_bound" if is_creator else "bound_record",
            }
        if material not in write:
            actions = []
            if is_creator:
                actions.append("append")
            if is_assignee:
                actions.append("set_status")
            write[material] = {
                "records": (
                    "own_or_bound" if is_creator else "bound_record"
                ),
                "actions": actions,
            }
