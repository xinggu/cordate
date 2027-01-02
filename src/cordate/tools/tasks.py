"""Translate task tools into the existing permission-checked state operations."""

from __future__ import annotations

import copy

from cordate.config.loader import handoff_outcomes
from cordate.config.schema import json_value_key
from cordate.errors import ResearchError
from cordate.state.triggers import (
    matching,
    rule_enabled,
    slot_key,
    slot_label,
    source_key,
    task_result_matches,
)
from cordate.state import tasks as task_state
from cordate.state.workflow import check_subject_pin
from cordate.task_requirements import (
    event_group_eligibility,
    group_claimable,
    requirements_from_record,
)
from cordate.util import digest


CLAIM_DEFAULT_LIMIT = 20
CLAIM_MAX_LIMIT = 50
CLAIM_REQUIREMENT_FIELDS = (
    "required_capabilities",
    "allowed_roles",
    "allowed_models",
    "allowed_executors",
    "dispatch_mode",
    "max_claims",
)
CLAIM_TITLE_FIELDS = (
    "title",
    "goal",
    "task",
    "question",
    "statement",
    "body",
    "name",
    "summary",
    "description",
)


def delegate_rule(config, rule_id):
    """A native submission rule describes state that a new record can enter."""
    rule = config.triggers.get(rule_id)
    if rule is None:
        return None
    schema = config.states[rule["material"]]
    if schema["kind"] not in {"list", "graph", "text", "document"}:
        return None
    conditions = rule["where"]
    proposal = schema.get("proposal")
    if conditions.get("record_state", "active") == "proposal":
        if not proposal or conditions.get("status", proposal["pending"]) != proposal["pending"]:
            return None
        action = "propose"
    elif conditions.get("record_state", "active") == "active":
        if ("status" in conditions
                and conditions["status"] != schema.get("initial_status")
                and conditions["status"] not in schema.get("creation_statuses", ())):
            return None
        action = "append"
    else:
        return None
    if any(key not in {"record_state", "record_type", "status"} and not key.startswith("domain.")
           for key in conditions):
        return None
    return rule, action


def writable_routes(config, layers, role_id=None):
    if not layers:
        return []
    routes = []
    for rule_id in config.triggers:
        eligible = delegate_rule(config, rule_id)
        if not eligible:
            continue
        rule, action = eligible
        material = rule["material"]
        if action == "propose":
            permitted = all(material in layer.get("propose", {}) for layer in layers)
        else:
            permitted = all({"append", "replace"} & set(layer.get("write", {}).get(material, {}).get("actions", ()))
                            for layer in layers)
        if permitted:
            routes.append(rule_id)
    spec = task_state.spec(config)
    if spec is not None:
        material = spec["material"]
        permitted = all(
            "append"
            in layer.get("write", {}).get(material, {}).get("actions", ())
            for layer in layers
        )
        if permitted:
            for kind, type_def in spec["types"].items():
                creators = type_def.get("create_roles") or []
                if creators and role_id is not None and role_id not in creators:
                    continue
                if kind not in routes:
                    routes.append(kind)
    return routes


def may_reply(config, resolved):
    role = resolved.get("character")
    layers = resolved.get("permissions_layers", ())
    spec = task_state.spec(config)
    if spec is not None and task_state.role_is_assignee(config, role):
        material = spec["material"]
        if all(
            "set_status"
            in layer.get("write", {}).get(material, {}).get("actions", ())
            for layer in layers
        ):
            return True
    if any(
        role in config.triggers[rule_id]["roles"] and all(
            "set_status" in layer.get("write", {}).get(config.triggers[rule_id]["material"], {}).get("actions", ())
            for layer in layers
        ) for rule_id in getattr(config, "task_result_rules", ())
    ):
        return True
    if any(
        "result" in rule and role in rule["roles"] and all(
            "set_status" in layer.get("write", {}).get(rule["material"], {}).get("actions", ())
            for layer in layers
        ) for rule in getattr(config, "triggers", {}).values()
    ):
        return True
    completion = config.characters.get(role, {}).get("task_completion", {})
    if not completion or completion.get("writer_roles") and role not in completion["writer_roles"]:
        return False
    action = "update" if "field" in completion else "set_status"
    return any(
        rule["roles"] == {role: 1} and completion.get("material") in (None, rule["material"])
        and all(action in layer.get("write", {}).get(rule["material"], {}).get("actions", ())
                for layer in layers)
        for rule in config.triggers.values()
    )


def _merge_condition(fields, path, expected):
    parent = fields
    for key in path[:-1]:
        if key not in parent and expected is None:
            return
        parent = parent.setdefault(key, {})
        if not isinstance(parent, dict):
            raise ResearchError("task_rule_conflict", "输入与交办规则的固定字段冲突")
    key = path[-1]
    if key not in parent and expected is not None:
        parent[key] = copy.deepcopy(expected)
    if json_value_key(parent.get(key)) != json_value_key(expected):
        raise ResearchError("task_rule_conflict", "输入与交办规则的固定字段冲突")


def delegate(config, args):
    spec = task_state.spec(config)
    rule_id = args.get("rule")
    if spec is not None and isinstance(rule_id, str) and rule_id in spec["types"]:
        if "replace_id" in args or "expected_revision" in args:
            raise ResearchError(
                "invalid_arguments",
                "新任务类型不支持 replace_id 或 expected_revision",
            )
        fields = args.get("fields")
        if not isinstance(fields, dict):
            raise ResearchError("invalid_arguments", "fields 必须是对象")
        unknown = sorted(set(fields) - {"input", "target", "priority"})
        if unknown:
            raise ResearchError(
                "invalid_arguments",
                "新任务类型字段只接受 input、target、priority",
                {"fields": unknown},
            )
        translated = {"material": spec["material"], "kind": rule_id}
        for key in ("input", "target", "priority"):
            if key in fields:
                translated[key] = copy.deepcopy(fields[key])
        return "state.task_create", translated
    eligible = delegate_rule(config, args["rule"])
    if eligible is None:
        raise ResearchError("task_rule", "此规则不能直接提交新任务")
    rule, action = eligible
    material = rule["material"]
    conditions = rule["where"]
    fields = copy.deepcopy(args["fields"])
    for key, expected in conditions.items():
        if key.startswith("domain."):
            _merge_condition(fields, key.split(".")[1:], expected)
    entry = {"domain": fields}
    if "record_type" in conditions:
        entry["record_type"] = conditions["record_type"]
    if action != "propose" and conditions.get("status") is not None:
        entry["status"] = conditions["status"]
    operation = {"material": material}
    revision = args.get("expected_revision")
    if "replace_id" in args:
        operation["id"] = args["replace_id"]
        if revision is not None:
            operation["expected_revision"] = revision
        if action == "append":
            return "state.replace", {**operation, "replacement": entry}
    elif revision is not None:
        raise ResearchError("invalid_arguments", "只有替换草稿或重交提案时才使用版本号")
    return "state." + action, {**operation, "entry": entry}


def reply(state, principal, args):
    control = state._control()
    execution = control["executions"].get(principal.execution_id)
    task_ref = (execution or {}).get("task_ref") or {}
    if task_state.is_task_material(state.config, task_ref.get("material")):
        if (
            principal.kind != "instance"
            or not principal.instance_id
            or not principal.execution_id
            or execution.get("finished")
            or execution.get("fenced")
        ):
            raise ResearchError("task_not_bound", "当前执行没有可回复的任务")
        if execution.get("task_ref") != task_ref or not isinstance(
            task_ref.get("id"), str
        ):
            raise ResearchError("task_not_bound", "当前执行没有可回复的任务")
        translated = {
            "material": task_ref["material"],
            "id": task_ref["id"],
            "result": args.get("result"),
        }
        for key in ("output", "reason", "evidence_refs", "expected_revision"):
            if key in args:
                translated[key] = args[key]
        return "state.task_reply", translated
    binding = (execution or {}).get("trigger") or {}
    event = control["trigger_events"].get(binding.get("event_id"))
    if not rule_enabled(state.config, event) or execution.get("task_ref") != event["source"]:
        raise ResearchError("task_not_bound", "当前执行没有可回复的任务")
    independent = event["trigger_id"] in getattr(state.config, "task_result_rules", ())
    if not independent and sum(event["roles"].values()) != 1:
        raise ResearchError("task_multiple_results", "多人各自交付时，请分别提交各自的成果记录")
    ref = event["source"]
    identity = source_key(event["trigger_id"], ref["material"], ref["id"])
    revision = event["source_revision"]
    if (control["trigger_sources"].get(identity) != event["id"]
            or args.get("expected_revision", revision) != revision
            or state.store.record_revision(ref["material"], ref["id"], "shared") != revision):
        raise ResearchError("conflict", "任务绑定的材料版本已经变化，请重新送审")
    # A workflow ticket also pins the version of the record it is about; the
    # authoritative check runs again in state validation.
    check_subject_pin(state, ref, execution)
    completion = state.config.characters[principal.role_id].get("task_completion", {})
    value = args["result"]
    rule = state.config.triggers[event["trigger_id"]]
    if "result" in rule and value not in handoff_outcomes(state.config.states, rule):
        raise ResearchError("task_result", "请选择此交接允许的正式结论")
    if independent:
        if "output" in args:
            raise ResearchError("invalid_arguments", "多人独立结论不支持结构化输出，请分别在成果记录中提交")
        return "task.record_result", {
            **ref, "status": value, "expected_revision": revision,
            **{key: args[key] for key in ("reason", "evidence_refs") if key in args},
        }
    if "result" not in rule and (not completion or completion.get("material") not in (None, ref["material"])
            or value not in completion.get("values", completion.get("status_in", ()))
            or completion.get("writer_roles") and principal.role_id not in completion["writer_roles"]):
        raise ResearchError("task_result", "当前角色不能提交此任务结论")
    if "result" not in rule and "field" in completion:
        if args.keys() & {"reason", "evidence_refs", "output"}:
            raise ResearchError("invalid_arguments", "此任务用业务字段结案，请与依据一并填写该材料中的字段")
        return "state.update", {**ref, "fields": {completion["field"]: value}, "expected_revision": revision}
    return "state.set_status", {
        **ref, "status": value, "expected_revision": revision,
        **{key: args[key] for key in ("reason", "evidence_refs", "output") if key in args},
    }


def _claim_limit(arguments):
    if not isinstance(arguments, dict):
        raise ResearchError("invalid_arguments", "Arguments must be an object")
    if set(arguments) - {"limit"}:
        raise ResearchError("invalid_arguments", "task.available accepts only limit")
    limit = arguments.get("limit", CLAIM_DEFAULT_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ResearchError("invalid_arguments", "limit must be an integer")
    return max(1, min(CLAIM_MAX_LIMIT, limit))


def _bound_to_task(record):
    return bool(
        isinstance(record, dict)
        and (record.get("task_key") or record.get("task_ref") or record.get("trigger"))
    )


def _claim_execution(state, principal):
    if (
        getattr(principal, "kind", None) != "instance"
        or not getattr(principal, "instance_id", None)
        or not getattr(principal, "execution_id", None)
    ):
        raise ResearchError(
            "claim_requires_resident_instance",
            "Only a registered instance execution can use task claim tools",
        )
    control = state._control()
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
        raise ResearchError(
            "execution_not_active",
            "Task claim tools require a current confirmed execution grant",
        )
    instance = state.store.get_local("instances", principal.instance_id)
    if not isinstance(instance, dict):
        raise ResearchError(
            "claim_requires_resident_instance",
            "The claiming instance is not registered on this node",
        )
    return control, execution, instance


def _claim_group(state, principal, instance):
    config = state.config
    group_id = instance.get("group_id")
    group = config.groups.get(group_id) if isinstance(group_id, str) else None
    if (
        not isinstance(group, dict)
        or group.get("character") != principal.role_id
        or instance.get("role_id") != principal.role_id
        or not group_claimable(config, group_id)
    ):
        raise ResearchError(
            "claim_not_enabled",
            "This instance group is not enabled for passive claiming",
            {"group": group_id},
        )
    resolved = config.resolve(group_id)
    return group_id, resolved


def _visible_title(state, principal, material, record, record_id):
    try:
        projected = state._guard(principal).read(material, record)
    except ResearchError:
        return None
    if not isinstance(projected, dict):
        return None
    domain = projected.get("domain") if isinstance(projected.get("domain"), dict) else {}
    candidates = [projected.get("title"), projected.get("topic_title")]
    candidates.extend(domain.get(field) for field in CLAIM_TITLE_FIELDS)
    candidates.append(projected.get("body"))
    for value in candidates:
        if isinstance(value, str):
            text_value = " ".join(value.split())
            if text_value:
                return text_value[:240]
    return f"{material} · {record_id}"


def _task_claim_items(state, control, principal, *, target=None):
    """Read-only projection of pending claimed tasks for one assignee role."""
    spec = task_state.spec(state.config)
    if spec is None:
        return []
    from cordate.task_center import encode_task_id

    material = spec["material"]
    claims = control.get("claims", {})
    rows = []
    for record in state.store.list_records(material):
        if not isinstance(record, dict):
            continue
        if record.get("record_state") != "active" or record.get("status") != "pending":
            continue
        domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
        if domain.get("dispatch") != "claimed":
            continue
        if domain.get("assignee") != principal.role_id:
            continue
        record_id = record.get("id")
        if not isinstance(record_id, str) or not record_id:
            continue
        if target is not None and (material, record_id) != target:
            continue
        key = task_state.task_key_for_record(material, record)
        if key is None or key in claims:
            continue
        kind = domain.get("kind")
        type_def = task_state.task_type(state.config, kind)
        if type_def is None:
            continue
        stage = domain.get("stage")
        if task_state.stage_definition(type_def, stage) is None:
            continue
        priority = domain.get("priority")
        assignee = domain.get("assignee")
        title = task_state.task_title(record, type_def)
        item = {
            "task_id": encode_task_id(material, record_id),
            "material": material,
            "record_id": record_id,
            "title": title,
            "kind": kind,
            "stage": stage,
            "priority": priority,
            "assignee": assignee,
            "requirements": {
                "dispatch": domain.get("dispatch"),
                "assignee": assignee,
                "priority": priority,
                "allowed_roles": [assignee] if isinstance(assignee, str) else [],
                "required_capabilities": [],
                "allowed_models": [],
                "allowed_executors": [],
                "max_claims": None,
            },
            "created_at": record.get("created_at"),
        }
        rows.append(
            (
                task_state.PRIORITY_RANK.get(priority, 99),
                str(record.get("created_at") or ""),
                record_id,
                key,
                item,
            )
        )
    rows.sort(key=lambda row: row[:4])
    return [row[4] for row in rows]


def resolve_task_id(state, task_id):
    """Resolve a direct record id or an encoded task id to (material, record_id)."""
    material = task_state.task_material(state.config)
    if material is None:
        raise ResearchError("invalid_task_id", "当前配置未启用任务系统")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ResearchError("invalid_task_id", "A nonempty task identifier is required")
    if task_id.startswith("task_"):
        from cordate.task_center import decode_task_id

        try:
            decoded_material, record_id = decode_task_id(task_id)
        except ResearchError:
            pass
        else:
            if decoded_material != material:
                raise ResearchError(
                    "invalid_task_id", "任务不属于当前任务材料"
                )
            return material, record_id
    return material, task_id


def manage(state, tool, arguments):
    """Translate task management tools to internal state task actions."""
    if not isinstance(arguments, dict):
        raise ResearchError("invalid_arguments", "Arguments must be an object")
    if tool == "task.set_priority":
        allowed = {"task_id", "priority", "reason"}
        required = ("task_id", "priority")
    elif tool == "task.resume":
        allowed = {"task_id", "reason"}
        required = ("task_id",)
    elif tool == "task.cancel":
        allowed = {"task_id", "reason"}
        required = ("task_id", "reason")
    else:
        raise ResearchError("unknown_tool", "Unknown task management tool")
    if set(arguments) - allowed or any(key not in arguments for key in required):
        raise ResearchError("invalid_arguments", "Unexpected or missing task arguments")
    material, record_id = resolve_task_id(state, arguments["task_id"])
    if tool == "task.set_priority":
        translated = {
            "material": material,
            "id": record_id,
            "priority": arguments["priority"],
        }
        if "reason" in arguments:
            translated["reason"] = arguments["reason"]
        return "state.task_set_priority", translated
    if tool == "task.resume":
        translated = {"material": material, "id": record_id}
        if "reason" in arguments:
            translated["reason"] = arguments["reason"]
        return "state.task_resume", translated
    reason = arguments.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ResearchError("invalid_arguments", "task.cancel requires a nonempty reason")
    return "state.task_cancel", {
        "material": material,
        "id": record_id,
        "reason": reason,
    }


def _claim_candidates(state, control, principal, group_id, resolved, *, target=None):
    from cordate.task_center import encode_task_id

    config = state.config
    claims = control.get("claims", {})
    events = control.get("trigger_events", {})
    ordered = []
    for event_id, event in events.items():
        if not isinstance(event, dict) or not isinstance(event.get("id"), str):
            continue
        if event.get("superseded") or not rule_enabled(config, event):
            continue
        ref = event.get("source")
        if not isinstance(ref, dict):
            continue
        if target is not None and (ref.get("material"), ref.get("id")) != target:
            continue
        ordered.append(event)
    ordered.sort(key=lambda item: (str(item.get("id")), str(item.get("trigger_id") or "")))
    candidates, failures = [], []
    for event in ordered:
        ref = event["source"]
        material, record_id = ref.get("material"), ref.get("id")
        if not isinstance(material, str) or not isinstance(record_id, str):
            continue
        record = state.store.get_record(material, record_id)
        if not isinstance(record, dict) or record.get("record_state") != event.get("source_state"):
            failures.append({"code": "task_not_claimable", "reason": "source_unavailable"})
            continue
        raw_rule = config.raw.get("triggers", {}).get(event.get("trigger_id"))
        if not isinstance(raw_rule, dict) or not matching(raw_rule, record):
            failures.append({"code": "task_not_claimable", "reason": "condition_not_matched"})
            continue
        try:
            requirements = requirements_from_record(record)
        except ResearchError:
            failures.append({"code": "task_not_claimable", "reason": "invalid_requirements"})
            continue
        if requirements.get("dispatch_mode") != "passive_claim":
            failures.append({"code": "task_not_claimable", "reason": "not_passive_claim"})
            continue
        max_claims = requirements.get("max_claims")
        if max_claims is not None:
            live = sum(
                1
                for claim in claims.values()
                if isinstance(claim, dict) and claim.get("task_ref") == ref
            )
            if live >= max_claims:
                failures.append({"code": "claim_limit_reached"})
                continue
        role_id = principal.role_id
        event_roles = event.get("roles") if isinstance(event.get("roles"), dict) else {}
        role_count = event_roles.get(role_id, 0)
        if isinstance(role_count, bool) or not isinstance(role_count, int) or role_count <= 0:
            failures.append({"code": "task_not_claimable", "reason": "role_not_in_event"})
            continue
        role = config.characters.get(role_id, {})
        completion = role.get("task_completion") or {}
        if (
            completion
            and completion.get("material") in (None, material)
            and task_result_matches(record, completion)
        ):
            failures.append({"code": "task_not_claimable", "reason": "task_completed"})
            continue
        eligibility = event_group_eligibility(
            config, group_id, event, requirements, resolved=resolved
        )
        if not eligibility.get("matched"):
            failures.append(
                {
                    "code": "eligibility_denied",
                    "group_id": group_id,
                    "reasons": copy.deepcopy(eligibility.get("reasons", [])),
                }
            )
            continue
        try:
            readable = state.check_trigger_input(
                {"event_id": event["id"], "index": 0, "attempt": 0},
                principal,
                allow_omission=True,
            )
        except ResearchError:
            readable = False
        if readable is not True:
            failures.append({"code": "trigger_source_unreadable"})
            continue
        title = _visible_title(state, principal, material, record, record_id)
        if title is None:
            failures.append({"code": "trigger_source_unreadable"})
            continue
        event_results = event.get("results") if isinstance(event.get("results"), dict) else {}
        event_closed = event.get("closed") if isinstance(event.get("closed"), dict) else {}
        for index in range(role_count):
            slot = slot_label(role_id, index)
            if event.get("resolution") is not None or slot in event_results:
                failures.append({"code": "task_not_claimable", "reason": "task_completed"})
                continue
            if slot in event_closed:
                failures.append({"code": "task_not_claimable", "reason": "slot_closed"})
                continue
            key = slot_key(event["id"], role_id, index)
            if claims.get(key) is not None:
                failures.append({"code": "task_claimed"})
                continue
            normalized = {
                field: copy.deepcopy(requirements[field])
                for field in CLAIM_REQUIREMENT_FIELDS
            }
            item = {
                "task_id": encode_task_id(material, record_id),
                "material": material,
                "record_id": record_id,
                "title": title,
                "rule_id": event.get("trigger_id"),
                "event_id": event["id"],
                "role_id": role_id,
                "index": index,
                "requirements": copy.deepcopy(normalized),
                "created_at": record.get("created_at"),
            }
            candidates.append(
                {
                    "item": item,
                    "task_key": key,
                    "task_ref": {"material": material, "id": record_id},
                    "trigger": {"event_id": event["id"], "index": index, "attempt": 0},
                    "sort_key": (
                        str(record.get("created_at") or ""),
                        str(event["id"]),
                        str(event.get("trigger_id") or ""),
                        role_id,
                        index,
                        item["task_id"],
                    ),
                }
            )
    candidates.sort(key=lambda candidate: candidate["sort_key"])
    return candidates, failures


def available_claimable(state, principal, arguments):
    """Read-only projection of passive_claim seats this instance may claim."""
    limit = _claim_limit(arguments)
    control, execution, instance = _claim_execution(state, principal)
    if instance.get("status") == "closed":
        return {"items": [], "reason": "instance_closed"}
    if _bound_to_task(execution) or _bound_to_task(instance):
        return {"items": [], "reason": "task_already_bound"}
    has_triggers = bool(state.config.raw.get("triggers"))
    has_tasks = task_state.spec(state.config) is not None
    if not has_triggers and not has_tasks:
        return {"items": [], "reason": "no_triggers"}
    try:
        group_id, resolved = _claim_group(state, principal, instance)
    except ResearchError as exc:
        return {"items": [], "reason": exc.code}
    items = []
    if has_triggers:
        candidates, _ = _claim_candidates(
            state, control, principal, group_id, resolved
        )
        items.extend(
            copy.deepcopy(candidate["item"]) for candidate in candidates
        )
    if has_tasks:
        items.extend(_task_claim_items(state, control, principal))
    items = items[:limit]
    if not items:
        return {"items": [], "reason": "no_claimable_tasks"}
    return {"items": items}


def _claim_new_task(
    state,
    principal,
    instance,
    material,
    record_id,
    task_id,
    operation_id,
):
    """Bind one claimed-mode task locally; shared admission arbitrates next round."""
    control = state._control()
    record = state.store.get_record(material, record_id)
    if not isinstance(record, dict) or record.get("record_state") != "active":
        raise ResearchError("task_not_claimable", "Task record is absent")
    if record.get("status") != "pending":
        raise ResearchError("task_not_claimable", "Task is not pending")
    domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
    if domain.get("dispatch") != "claimed":
        raise ResearchError("task_not_claimable", "Task does not use claimed dispatch")
    if domain.get("assignee") != principal.role_id:
        raise ResearchError("task_not_claimable", "Task is assigned to another role")
    type_def = task_state.task_type(state.config, domain.get("kind"))
    if type_def is None:
        raise ResearchError("task_not_claimable", "Task type is not configured")
    key = task_state.task_key_for_record(material, record)
    if key is None:
        raise ResearchError("task_not_claimable", "Task stage binding is invalid")
    if key in control.get("claims", {}):
        raise ResearchError("task_claimed", "Task already has a live claimant")
    local_before = state.store.get_local("instances", principal.instance_id)
    if not isinstance(local_before, dict):
        raise ResearchError(
            "claim_requires_resident_instance",
            "The claiming instance is not registered on this node",
        )
    if _bound_to_task(local_before):
        raise ResearchError(
            "task_already_bound",
            "This instance already has a bound task",
        )
    task_ref = {"material": material, "id": record_id}
    local = copy.deepcopy(local_before)
    local.update(
        task_key=key,
        task_ref=copy.deepcopy(task_ref),
        trigger=None,
        current_task=copy.deepcopy(task_ref),
        binding_kind="task",
    )
    local.pop("claim_candidate", None)
    local.pop("next_run_at", None)
    try:
        state.store.put_local("instances", principal.instance_id, local)
    except Exception as exc:
        raise ResearchError(
            "local_binding_failed",
            "The local task binding could not be saved before claiming",
            {"type": type(exc).__name__},
        ) from exc
    return {
        "status": "committed",
        "operation_id": operation_id,
        "task_id": task_id,
        "result": {
            "material": material,
            "record_id": record_id,
            "task_key": key,
            "task_ref": copy.deepcopy(task_ref),
            "kind": "task",
        },
        "next_round": True,
    }


async def claim_passive_task(state, principal, arguments, *, operation_id):
    """Claim one eligible passive_claim seat and bind it for the next round."""
    if not isinstance(arguments, dict) or set(arguments) != {"task_id"}:
        raise ResearchError("invalid_arguments", "task.claim accepts only task_id")
    task_id = arguments.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ResearchError("invalid_task_id", "A nonempty task identifier is required")
    from cordate.task_center import decode_task_id

    material, record_id = decode_task_id(task_id)
    control, execution, instance = _claim_execution(state, principal)
    if instance.get("status") == "closed" or instance.get("close_mode") == "immediate":
        raise ResearchError(
            "claim_requires_resident_instance",
            "Closed or stopping instances cannot claim tasks",
        )
    if _bound_to_task(execution) or _bound_to_task(instance):
        raise ResearchError(
            "task_already_bound",
            "This instance already has a bound task",
        )
    has_triggers = bool(state.config.raw.get("triggers"))
    has_tasks = task_state.spec(state.config) is not None
    if not has_triggers and not has_tasks:
        raise ResearchError("task_not_claimable", "No trigger rules are configured")
    group_id, resolved = _claim_group(state, principal, instance)
    if has_tasks and task_state.is_task_material(state.config, material):
        return _claim_new_task(
            state,
            principal,
            instance,
            material,
            record_id,
            task_id,
            operation_id,
        )
    if not has_triggers:
        raise ResearchError("task_not_claimable", "No trigger rules are configured")
    record = state.store.get_record(material, record_id)
    if not isinstance(record, dict):
        raise ResearchError("task_not_claimable", "Task record is absent")
    try:
        requirements = requirements_from_record(record)
    except ResearchError:
        raise ResearchError(
            "task_not_claimable", "Task eligibility metadata is invalid"
        ) from None
    if requirements.get("dispatch_mode") != "passive_claim":
        raise ResearchError("task_not_claimable", "Task is not dispatched as passive_claim")
    candidates, failures = _claim_candidates(
        state,
        control,
        principal,
        group_id,
        resolved,
        target=(material, record_id),
    )
    if not candidates:
        for code, message in (
            ("claim_limit_reached", "Task has reached its passive claim limit"),
            ("task_claimed", "Task seat already has a live claimant"),
            ("eligibility_denied", "This instance group is not eligible for the task"),
            ("trigger_source_unreadable", "This instance cannot read the task source"),
        ):
            failure = next((row for row in failures if row.get("code") == code), None)
            if failure is not None:
                details = {key: value for key, value in failure.items() if key != "code"}
                raise ResearchError(code, message, details or None)
        reasons = sorted({row.get("reason") for row in failures if row.get("reason")})
        raise ResearchError(
            "task_not_claimable",
            "No open passive_claim seat matches this instance",
            {"reasons": reasons} if reasons else None,
        )
    chosen = candidates[0]
    task_key = chosen["task_key"]
    task_ref = copy.deepcopy(chosen["task_ref"])
    trigger = copy.deepcopy(chosen["trigger"])
    command = {
        "kind": "claim_task",
        "execution_id": principal.execution_id,
        "instance_id": principal.instance_id,
        "node_id": principal.node_id,
        "role_id": principal.role_id,
        "task_key": task_key,
        "task_ref": task_ref,
        "trigger": trigger,
        "claim_id": "claim_" + digest([operation_id, task_key]),
    }
    # Bind the resident instance locally *before* committing the shared claim.
    # A crash before the control commit leaves a trigger-bound instance with no
    # claim, which the normal reconciler safely stops without stranding a
    # shared claim in the pool.  A crash after the commit then already has the
    # local binding needed for the next round.
    local_before = state.store.get_local("instances", principal.instance_id)
    if not isinstance(local_before, dict):
        raise ResearchError(
            "claim_requires_resident_instance",
            "The claiming instance is not registered on this node",
        )
    if _bound_to_task(local_before):
        raise ResearchError(
            "task_already_bound",
            "This instance already has a bound task",
        )
    local = copy.deepcopy(local_before)
    local.update(
        task_key=task_key,
        task_ref=copy.deepcopy(task_ref),
        trigger=copy.deepcopy(trigger),
        current_task=copy.deepcopy(task_ref),
    )
    local.pop("claim_candidate", None)
    local.pop("next_run_at", None)
    try:
        state.store.put_local("instances", principal.instance_id, local)
    except Exception as exc:
        raise ResearchError(
            "local_binding_failed",
            "The local task binding could not be saved before claiming",
            {"type": type(exc).__name__},
        ) from exc
    try:
        receipt = await state.submit_control_change(command, operation_id=operation_id)
    except BaseException:
        state.store.put_local("instances", principal.instance_id, local_before)
        raise
    if not isinstance(receipt, dict):
        # The shared result is uncertain. Keep the local binding so the normal
        # reconciler either admits it (if the claim committed) or stops the
        # unclaimed trigger without reopening a duplicate path.
        return {
            "status": "unknown",
            "operation_id": operation_id,
            "task_id": task_id,
            "error": {
                "code": "invalid_control_receipt",
                "message": "Task claim receipt was not an object",
            },
        }
    status = receipt.get("status")
    if status == "rejected":
        state.store.put_local("instances", principal.instance_id, local_before)
        error = receipt.get("error")
        return {
            "status": "rejected",
            "operation_id": receipt.get("operation_id", operation_id),
            "task_id": task_id,
            "error": copy.deepcopy(error)
            if isinstance(error, dict)
            else {"code": "claim_rejected", "message": "The shared claim was rejected"},
        }
    if status != "committed":
        return {
            **copy.deepcopy(receipt),
            "status": status if isinstance(status, str) and status else "unknown",
            "operation_id": receipt.get("operation_id", operation_id),
            "task_id": task_id,
        }
    result = copy.deepcopy(receipt.get("result", receipt))
    return {
        "status": "committed",
        "operation_id": receipt.get("operation_id", operation_id),
        "task_id": task_id,
        "result": result,
        "next_round": True,
    }
