"""Task-centric state semantics on top of the native confirmed state channel.

A task is one record in the generated task material.  Its core ``status`` is
the system lifecycle (pending/claimed/active/waiting/suspended/completed/failed/
cancelled), while ``domain.stage``, ``domain.stage_results`` and
``domain.outcome`` carry the finite business workflow separately.  Task actions
only write the task record itself; scientific/business changes are always made
with ordinary ``state.*`` tools by the role that owns them.
"""

from __future__ import annotations

import copy

from cordate.config.tasks import (
    DEFAULT_DISPATCH,
    DEFAULT_PRIORITY,
    DISPATCH_MODES,
    LIFECYCLE_STATUSES,
    PRIORITIES,
    TERMINAL_STATUSES,
)
from cordate.errors import ResearchError

from .control_rows import control_changes
from .permissions import fail
from .workflow import _ref_revision, written_by

PRIORITY_RANK = {name: index for index, name in enumerate(PRIORITIES)}
TASK_ACTIONS = frozenset(
    {
        "task_create",
        "task_reply",
        "task_set_priority",
        "task_resume",
        "task_cancel",
    }
)
OPEN_STATUSES = frozenset(
    {"pending", "claimed", "active", "waiting", "suspended"}
)


# ---------------------------------------------------------------------------
# Configuration / record predicates shared with runtime and task center


def spec(config):
    """Return normalized ``raw["tasks"]`` metadata, or None when unconfigured."""
    value = (getattr(config, "raw", None) or {}).get("tasks")
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("material"), str)
        or not isinstance(value.get("types"), dict)
        or not value["types"]
    ):
        return None
    return value


def task_material(config):
    value = spec(config)
    return value["material"] if value else None


def is_task_material(config, material):
    return isinstance(material, str) and task_material(config) == material


def task_type(config, kind):
    value = spec(config)
    if value is None or not isinstance(kind, str):
        return None
    definition = value["types"].get(kind)
    return definition if isinstance(definition, dict) else None


def stage_definition(type_def, stage_id):
    stages = type_def.get("stages") if isinstance(type_def, dict) else None
    stage = stages.get(stage_id) if isinstance(stages, dict) else None
    return stage if isinstance(stage, dict) else None


def initial_stage(type_def):
    if not isinstance(type_def, dict):
        return None
    value = type_def.get("initial_stage")
    if isinstance(value, str) and value:
        return value
    stages = type_def.get("stages")
    if isinstance(stages, dict) and stages:
        return next(iter(stages))
    return None


def is_terminal_status(value):
    status = value.get("status") if isinstance(value, dict) else value
    return isinstance(status, str) and status in TERMINAL_STATUSES


def is_open_task(record):
    return (
        isinstance(record, dict)
        and record.get("record_state") == "active"
        and not is_terminal_status(record.get("status"))
    )


def task_key(material, record_id, stage, stage_attempt):
    """The fixed runtime binding key for one task-stage attempt."""
    return f"task:{material}:{record_id}:{stage}:{stage_attempt}"


def task_key_for_record(material, record):
    """Return the fixed binding key for a task record, or None if malformed."""
    if not isinstance(record, dict):
        return None
    domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
    stage = domain.get("stage")
    attempt = domain.get("stage_attempt")
    record_id = record.get("id")
    if (
        not isinstance(stage, str)
        or not stage
        or type(attempt) is not int
        or attempt < 1
        or not isinstance(record_id, str)
        or not record_id
    ):
        return None
    return task_key(material, record_id, stage, attempt)


def task_title(record, type_def=None):
    domain = record.get("domain") if isinstance(record, dict) and isinstance(record.get("domain"), dict) else {}
    kind = domain.get("kind") if isinstance(domain.get("kind"), str) else None
    if isinstance(type_def, dict):
        title = type_def.get("title")
        if isinstance(title, str) and title.strip():
            return title
    return kind or "task"


def role_is_assignee(config, role_id):
    """Whether a role can own a task of any type/stage (including transfers)."""
    value = spec(config)
    if value is None or not isinstance(role_id, str):
        return False
    for type_def in value["types"].values():
        if type_def.get("assignee") == role_id:
            return True
        for stage in (type_def.get("stages") or {}).values():
            if stage.get("assignee") == role_id:
                return True
            for route in (stage.get("outcomes") or {}).values():
                transfer = route.get("transfer") if isinstance(route, dict) else None
                if isinstance(transfer, dict) and transfer.get("role") == role_id:
                    return True
    return False


# ---------------------------------------------------------------------------
# Validation helpers


def _text_arg(value, path, *, allow_empty=False):
    if value is None and allow_empty:
        return None
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        fail("invalid_arguments", f"{path} 须为非空字符串")
    return value


def _priority_arg(value, path="priority"):
    if not isinstance(value, str) or value not in PRIORITIES:
        fail("invalid_arguments", f"{path} 只能是 P0、P1、P2、P3")
    return value


def _evidence_refs(args):
    refs = args.get("evidence_refs", [])
    if not isinstance(refs, list):
        fail("invalid_arguments", "evidence_refs 须为引用列表")
    for ref in refs:
        if (
            not isinstance(ref, dict)
            or set(ref) != {"material", "id"}
            or not all(isinstance(value, str) and value for value in ref.values())
        ):
            fail("invalid_arguments", "evidence_refs 每项须为 {material, id}")
    return refs


def _validate_input(service, type_def, supplied, acl, owner):
    contract = type_def.get("input")
    if not isinstance(contract, dict):
        if supplied not in (None, {}):
            fail("invalid_record", "此任务类型未声明输入字段")
        return {}, {}
    if supplied is None:
        supplied = {}
    if not isinstance(supplied, dict):
        fail("invalid_record", "任务输入必须是对象")
    unknown = sorted(set(supplied) - set(contract))
    if unknown:
        fail("invalid_record", "任务输入包含未声明字段: " + ", ".join(unknown))
    for name, field in contract.items():
        if name not in supplied:
            if isinstance(field, dict) and field.get("required"):
                fail("invalid_record", "任务输入缺少必填字段: " + name)
            continue
        service._value(supplied[name], field, acl, owner)
    pins = {}
    for name, field in contract.items():
        if (
            name not in supplied
            or not isinstance(field, dict)
            or field.get("pin") is not True
            or field.get("type") != "record_ref"
        ):
            continue
        ref = supplied[name]
        pins[name] = {
            "material": ref["material"],
            "id": ref["id"],
            "revision": _ref_revision(service, ref, acl, owner),
        }
    return copy.deepcopy(supplied), pins


def _validate_stage_result(service, type_def, stage_def, supplied, output, acl, owner):
    contract = stage_def.get("result")
    has_contract = isinstance(contract, dict)
    if not supplied or output is None:
        if has_contract:
            missing = sorted(
                name
                for name, field in contract.items()
                if isinstance(field, dict) and field.get("required")
            )
            if missing:
                fail(
                    "invalid_record",
                    "阶段结果缺少必填字段: " + ", ".join(missing),
                )
        return {}
    if not isinstance(output, dict):
        fail("invalid_record", "阶段结果必须是对象")
    if not has_contract:
        if output:
            fail("invalid_record", "当前阶段未声明结果字段")
        return {}
    unknown = sorted(set(output) - set(contract))
    if unknown:
        fail("invalid_record", "阶段结果包含未声明字段: " + ", ".join(unknown))
    for name, field in contract.items():
        if name not in output:
            if isinstance(field, dict) and field.get("required"):
                fail("invalid_record", "阶段结果缺少必填字段: " + name)
            continue
        service._value(output[name], field, acl, owner)
    return copy.deepcopy(output)


def _validate_evidence(service, refs, acl, owner):
    targets = []
    for ref in refs:
        targets.append(service._reference(ref, acl, owner))
    return targets


def _written_by_principal(record, principal):
    author = record.get("author") if isinstance(record, dict) else None
    writer = record.get("_status_writer") if isinstance(record, dict) else None
    actor = principal.actor_id
    return bool(
        (isinstance(author, dict) and author.get("id") == actor)
        or (
            isinstance(writer, dict)
            and writer.get("instance_id") == actor
        )
    )


def _check_task_pins(service, record, execution):
    """Pinned input references must remain active at their handed-over version."""
    pins = _domain(record).get("pins")
    if not isinstance(pins, dict):
        return
    for pin in pins.values():
        if not isinstance(pin, dict):
            fail("conflict", "任务钉住信息无效")
        material = pin.get("material")
        record_id = pin.get("id")
        if not isinstance(material, str) or not isinstance(record_id, str):
            fail("conflict", "任务钉住信息无效")
        current = service.store.get_record(material, record_id)
        if current is None or current.get("record_state") != "active":
            fail("conflict", "任务钉住的记录已不存在或已作废")
        if current.get("_revision") != pin.get("revision") and not written_by(
            current, execution
        ):
            fail("conflict", "任务钉住的记录版本已经变化，请重新创建或更新任务")


# ---------------------------------------------------------------------------
# Record mutation helpers


def _domain(record):
    domain = record.get("domain")
    if not isinstance(domain, dict):
        domain = {}
        record["domain"] = domain
    return domain


def _require_active_task(service, material, record_id):
    old = service.store.get_record(material, record_id, "shared")
    if not old:
        fail("not_found_or_not_visible", "任务记录不存在或不可见")
    if old.get("record_state") != "active":
        fail("invalid_task", "任务记录已作废")
    return old


def _check_revision(command, old):
    expected = command.get("expected_revision")
    if expected is not None and old.get("_revision") != expected:
        fail("conflict", "任务记录已变化，请刷新后重试")


def _touch(service, command, principal, record):
    record["updated_at"] = command.get("time")
    record["updated_by"] = service._author(principal)


def _require_open(record, action):
    if is_terminal_status(record.get("status")):
        fail("conflict", "任务已终态，不能执行 " + action)


def _append_priority_history(record, new_priority, reason, at):
    domain = _domain(record)
    history = domain.get("priority_history")
    if not isinstance(history, list):
        history = []
        domain["priority_history"] = history
    history.append(
        {
            "from": domain.get("priority"),
            "to": new_priority,
            "reason": reason,
            "at": at,
        }
    )
    domain["priority"] = new_priority


def _stage_occurrences(stage_results, stage_id):
    return sum(
        1
        for item in stage_results
        if isinstance(item, dict) and item.get("stage") == stage_id
    )


def _apply_stage_fields(record, stage_def):
    domain = _domain(record)
    domain["assignee"] = stage_def["assignee"]
    domain["dispatch"] = stage_def["dispatch"]
    domain["preemptible"] = bool(stage_def.get("preemptible", True))


def _resolve_priority(record, route, target_stage):
    """Return (new_priority, reason) when a route/stage rule sets one."""
    domain = _domain(record)
    current = domain.get("priority")
    if isinstance(route, dict) and route.get("priority") is not None:
        return route["priority"], "outcome"
    if isinstance(target_stage, dict) and target_stage.get("priority") is not None:
        return target_stage["priority"], "stage"
    return current, None


def _apply_priority(record, route, target_stage, outcome, at, *, stage_id=None):
    current = _domain(record).get("priority")
    new_priority, source = _resolve_priority(record, route, target_stage)
    if source is None or new_priority == current:
        return current
    reason = (
        f"outcome:{outcome}" if source == "outcome" else f"stage:{stage_id}"
    )
    _append_priority_history(record, new_priority, reason, at)
    return new_priority


# ---------------------------------------------------------------------------
# Task state actions


def task_create(service, command, acl, principal):
    args = command["args"]
    material = args["material"]
    if not is_task_material(service.config, material):
        fail("invalid_arguments", "该材料不是任务系统生成的任务材料")
    kind = args.get("kind")
    type_def = task_type(service.config, kind)
    if type_def is None:
        fail("invalid_arguments", "未声明的任务类型")
    create_roles = type_def.get("create_roles") or []
    if create_roles and not principal.admin and principal.role_id not in create_roles:
        fail("permission_denied", "当前角色不在该任务类型的 create_roles 中")
    acl.write(material, "append")
    target = args.get("target")
    if target is not None:
        target = _text_arg(target, "target")
    priority = args.get("priority")
    if priority is not None:
        priority = _priority_arg(priority)
    else:
        priority = type_def.get("initial_priority") or DEFAULT_PRIORITY
    initial = initial_stage(type_def)
    stage_def = stage_definition(type_def, initial)
    if stage_def is None:
        fail("invalid_config", "任务类型缺少初始阶段")
    input_value, pins = _validate_input(
        service, type_def, args.get("input"), acl, "shared"
    )
    domain = {
        "kind": kind,
        "stage": initial,
        "stage_attempt": 1,
        "priority": priority,
        "priority_history": [],
        "stage_results": [],
        "assignee": stage_def["assignee"],
        "dispatch": stage_def.get("dispatch", DEFAULT_DISPATCH),
        "preemptible": bool(stage_def.get("preemptible", True)),
        "input": input_value,
        "pins": pins,
    }
    if target is not None:
        domain["target"] = target
    schema = acl.definition(material)
    service._domain(schema, domain, acl, "shared")
    record = service._base(command, "item", schema)
    record["status"] = "pending"
    record["domain"] = domain
    _touch(service, command, principal, record)
    return {
        "records": [(material, "shared", record)],
        "shared": {},
        "result": {
            "material": material,
            "record_ids": [record["id"]],
            "kind": kind,
            "stage": initial,
            "priority": priority,
        },
    }


def _execution_for_task(service, principal, material, record_id, *, itemized=True):
    if (
        principal.kind != "instance"
        or not principal.instance_id
        or not principal.execution_id
    ):
        fail("task_not_bound", "只有绑定到该任务的执行可以提交任务结果")
    control = service._control(itemized=itemized)
    execution = control.get("executions", {}).get(principal.execution_id)
    if (
        not isinstance(execution, dict)
        or execution.get("finished")
        or execution.get("fenced")
        or any(
            execution.get(key) != getattr(principal, key)
            for key in ("node_id", "role_id", "instance_id")
        )
    ):
        fail("execution_not_active", "当前执行授权不活跃")
    if execution.get("task_ref") != {"material": material, "id": record_id}:
        fail("task_not_bound", "当前执行未绑定到该任务")
    if execution.get("task_reply_operation"):
        fail("task_not_bound", "本次执行已提交过任务结果")
    return control, execution


def task_reply(service, command, acl, principal, *, itemized=True):
    args = command["args"]
    material = args["material"]
    record_id = args["id"]
    if not is_task_material(service.config, material):
        fail("invalid_arguments", "该材料不是任务系统生成的任务材料")
    control, execution = _execution_for_task(
        service, principal, material, record_id, itemized=itemized
    )
    old = _require_active_task(service, material, record_id)
    _check_revision(command, old)
    _require_open(old, "task.reply")
    if old.get("status") not in {"pending", "claimed", "active"}:
        fail("invalid_status", "任务当前状态不可提交结果")
    current_key = task_key_for_record(material, old)
    if current_key is None or execution.get("task_key") != current_key:
        fail("task_not_bound", "当前执行绑定的任务阶段已变化，请重新领取")
    _check_task_pins(service, old, execution)
    acl.write(material, "set_status", old)
    type_def = task_type(service.config, _domain(old).get("kind"))
    if type_def is None:
        fail("invalid_task", "任务类型未在当前配置中声明")
    domain = _domain(old)
    stage_id = domain.get("stage")
    stage_def = stage_definition(type_def, stage_id)
    if stage_def is None:
        fail("invalid_task", "任务的当前阶段不在配置中")
    outcome = args.get("result")
    if not isinstance(outcome, str) or not outcome.strip():
        fail("invalid_arguments", "result 须为当前阶段的 outcome")
    outcomes = stage_def.get("outcomes") or {}
    if outcome not in outcomes:
        fail("invalid_arguments", "当前阶段不接受该 outcome")
    route = outcomes[outcome]
    supplied = "output" in args
    result = _validate_stage_result(
        service,
        type_def,
        stage_def,
        supplied,
        args.get("output"),
        acl,
        "shared",
    )
    reason = args.get("reason")
    if reason is not None and not isinstance(reason, str):
        fail("invalid_arguments", "reason 须为字符串")
    refs = _evidence_refs(args)
    evidence_targets = _validate_evidence(service, refs, acl, "shared")
    if route.get("require_reason") and not (isinstance(reason, str) and reason.strip()):
        fail("invalid_arguments", "该阶段要求提交 reason")
    if route.get("require_evidence") and not refs:
        fail("invalid_arguments", "该阶段要求提交 evidence_refs")
    if route.get("evidence_must_be_written"):
        if not refs:
            fail("invalid_arguments", "该阶段要求提交由本次执行写入的证据")
        if not any(_written_by_principal(target, principal) for target in evidence_targets):
            fail("invalid_reference", "证据引用中没有本次执行写入的记录")
    new = copy.deepcopy(old)
    new_domain = _domain(new)
    stage_results = new_domain.get("stage_results")
    if not isinstance(stage_results, list):
        stage_results = []
        new_domain["stage_results"] = stage_results
    at = command["time"]
    actor = {"role_id": principal.role_id, "instance_id": principal.instance_id}
    transition = copy.deepcopy(route)
    entry = {
        "stage": stage_id,
        "attempt": new_domain.get("stage_attempt"),
        "outcome": outcome,
        "result": result,
        "reason": reason,
        "evidence_refs": copy.deepcopy(refs),
        "at": at,
        "actor": actor,
        "transition": transition,
    }
    stage_results.append(entry)
    new_priority = new_domain.get("priority")
    if "next" in route:
        target_stage_id = route["next"]
        target_stage = stage_definition(type_def, target_stage_id)
        if target_stage is None:
            fail("invalid_config", "路由目标阶段不在配置中")
        attempt = _stage_occurrences(stage_results, target_stage_id) + 1
        new_domain["stage"] = target_stage_id
        new_domain["stage_attempt"] = attempt
        new_domain.pop("waiting_reason", None)
        _apply_stage_fields(new, target_stage)
        new_priority = _apply_priority(
            new, route, target_stage, outcome, at, stage_id=target_stage_id
        )
        new["status"] = "pending"
    elif "complete" in route:
        new_domain["outcome"] = route["complete"]
        new_domain.pop("waiting_reason", None)
        new_priority = _apply_priority(
            new, route, None, outcome, at, stage_id=stage_id
        )
        new["status"] = "completed"
    elif "wait" in route:
        wait_value = route["wait"]
        new_domain["waiting_reason"] = (
            wait_value if isinstance(wait_value, str) else (reason or "")
        )
        new_priority = _apply_priority(
            new, route, None, outcome, at, stage_id=stage_id
        )
        new["status"] = "waiting"
    else:
        transfer = route.get("transfer") or {}
        target_stage_id = transfer.get("stage", stage_id)
        target_stage = stage_definition(type_def, target_stage_id)
        if target_stage is None:
            fail("invalid_config", "transfer 目标阶段不在配置中")
        changed_stage = target_stage_id != stage_id
        if changed_stage:
            new_domain["stage"] = target_stage_id
            new_domain["stage_attempt"] = (
                _stage_occurrences(stage_results, target_stage_id) + 1
            )
        new_domain["assignee"] = (
            transfer.get("role")
            or (target_stage["assignee"] if changed_stage else new_domain.get("assignee"))
        )
        new_domain["dispatch"] = (
            transfer.get("dispatch")
            or (target_stage["dispatch"] if changed_stage else new_domain.get("dispatch"))
        )
        if changed_stage:
            new_domain["preemptible"] = bool(target_stage.get("preemptible", True))
        new_domain.pop("waiting_reason", None)
        new_priority = _apply_priority(
            new,
            route,
            target_stage if changed_stage else None,
            outcome,
            at,
            stage_id=target_stage_id,
        )
        new["status"] = "pending"
    new["_status_writer"] = service._writer(command)
    _touch(service, command, principal, new)
    # Mark this admitted execution as having consumed its single task reply.
    # This is control bookkeeping only; the task record remains authoritative.
    execution["task_reply_operation"] = command["operation_id"]
    shared, removed = control_changes(control, itemized)
    return {
        "records": [(material, "shared", new)],
        "shared": shared,
        "removed_keys": removed,
        "result": {
            "material": material,
            "record_ids": [new["id"]],
            "status": new["status"],
            "stage": new_domain.get("stage"),
            "stage_attempt": new_domain.get("stage_attempt"),
            "outcome": new_domain.get("outcome"),
            "priority": new_priority,
            "execution_id": execution["execution_id"],
        },
    }


def task_set_priority(service, command, acl, principal):
    args = command["args"]
    material = args["material"]
    record_id = args["id"]
    if not is_task_material(service.config, material):
        fail("invalid_arguments", "该材料不是任务系统生成的任务材料")
    old = _require_active_task(service, material, record_id)
    _check_revision(command, old)
    _require_open(old, "task.set_priority")
    acl.write(material, "update", old)
    priority = _priority_arg(args.get("priority"))
    reason = args.get("reason")
    if reason is not None and not isinstance(reason, str):
        fail("invalid_arguments", "reason 须为字符串")
    new = copy.deepcopy(old)
    _append_priority_history(new, priority, reason, command["time"])
    _touch(service, command, principal, new)
    return {
        "records": [(material, "shared", new)],
        "shared": {},
        "result": {
            "material": material,
            "record_ids": [new["id"]],
            "status": new.get("status"),
            "priority": priority,
        },
    }


def task_resume(service, command, acl, principal):
    args = command["args"]
    material = args["material"]
    record_id = args["id"]
    if not is_task_material(service.config, material):
        fail("invalid_arguments", "该材料不是任务系统生成的任务材料")
    old = _require_active_task(service, material, record_id)
    _check_revision(command, old)
    _require_open(old, "task.resume")
    status = old.get("status")
    if status not in {"waiting", "suspended"}:
        fail("invalid_status", "只有 waiting 或 suspended 的任务可以恢复")
    acl.write(material, "update", old)
    new = copy.deepcopy(old)
    new["status"] = "pending"
    new["_status_writer"] = service._writer(command)
    _domain(new).pop("waiting_reason", None)
    _touch(service, command, principal, new)
    return {
        "records": [(material, "shared", new)],
        "shared": {},
        "result": {
            "material": material,
            "record_ids": [new["id"]],
            "status": "pending",
            "priority": _domain(new).get("priority"),
        },
    }


def task_cancel(service, command, acl, principal):
    args = command["args"]
    material = args["material"]
    record_id = args["id"]
    if not is_task_material(service.config, material):
        fail("invalid_arguments", "该材料不是任务系统生成的任务材料")
    old = _require_active_task(service, material, record_id)
    _check_revision(command, old)
    _require_open(old, "task.cancel")
    acl.write(material, "update", old)
    reason = _text_arg(args.get("reason"), "reason")
    new = copy.deepcopy(old)
    new["status"] = "cancelled"
    new["_status_writer"] = service._writer(command)
    new["status_note"] = {
        "reason": reason,
        "author": service._author(principal),
    }
    _domain(new).pop("waiting_reason", None)
    _touch(service, command, principal, new)
    return {
        "records": [(material, "shared", new)],
        "shared": {},
        "result": {
            "material": material,
            "record_ids": [new["id"]],
            "status": "cancelled",
            "priority": _domain(new).get("priority"),
        },
    }


_TASK_HANDLERS = {
    "task_create": task_create,
    "task_reply": task_reply,
    "task_set_priority": task_set_priority,
    "task_resume": task_resume,
    "task_cancel": task_cancel,
}


def evaluate_task_action(service, command, acl, principal, *, itemized=True):
    """Dispatch one task state action inside StateService.evaluate."""
    action = command.get("action")
    if action == "task_reply":
        return task_reply(
            service, command, acl, principal, itemized=itemized
        )
    handler = _TASK_HANDLERS.get(action)
    if handler is None:
        fail("invalid_operation", "未知的任务命令")
    return handler(service, command, acl, principal)
