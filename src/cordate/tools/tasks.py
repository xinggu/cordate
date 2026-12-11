"""Translate task tools into the existing permission-checked state operations."""

from __future__ import annotations

import copy

from cordate.config.loader import handoff_outcomes
from cordate.config.schema import json_value_key
from cordate.errors import ResearchError
from cordate.state.triggers import rule_enabled, source_key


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


def writable_routes(config, layers):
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
    return routes


def may_reply(config, resolved):
    role = resolved.get("character")
    layers = resolved.get("permissions_layers", ())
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
    completion = state.config.characters[principal.role_id].get("task_completion", {})
    value = args["result"]
    rule = state.config.triggers[event["trigger_id"]]
    if "result" in rule and value not in handoff_outcomes(state.config.states, rule):
        raise ResearchError("task_result", "请选择此交接允许的正式结论")
    if independent:
        return "task.record_result", {
            **ref, "status": value, "expected_revision": revision,
            **{key: args[key] for key in ("reason", "evidence_refs") if key in args},
        }
    if "result" not in rule and (not completion or completion.get("material") not in (None, ref["material"])
            or value not in completion.get("values", completion.get("status_in", ()))
            or completion.get("writer_roles") and principal.role_id not in completion["writer_roles"]):
        raise ResearchError("task_result", "当前角色不能提交此任务结论")
    if "result" not in rule and "field" in completion:
        if args.keys() & {"reason", "evidence_refs"}:
            raise ResearchError("invalid_arguments", "此任务用业务字段结案，请与依据一并填写该材料中的字段")
        return "state.update", {**ref, "fields": {completion["field"]: value}, "expected_revision": revision}
    return "state.set_status", {
        **ref, "status": value, "expected_revision": revision,
        **{key: args[key] for key in ("reason", "evidence_refs") if key in args},
    }
