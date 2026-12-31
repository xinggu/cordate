"""Describe the current execution's grants without fetching research records."""
from ..errors import ResearchError
from cordate.config.loader import uses_status_transitions, writable_statuses
from .permissions import Permissions, path_allowed, grant_allows_status
from .workflow import subject_ref


def field_scope(grants):
    """Intersect path prefixes; None means unrestricted and [] means no fields."""
    limits = [g["fields"] for g in grants if "fields" in g]
    if not limits:
        return None
    candidates = dict.fromkeys(path for paths in limits for path in paths)
    return sorted(path for path in candidates if all(path_allowed(path, paths) for paths in limits))


def _grant(acl, category, material):
    try:
        return acl.specs(category, material)
    except ResearchError:
        return []


def _scope(grants, material, bound, triggered, proposal_source, *, reading, configuration_preview=False,
           subject_material=None):
    limits = {g.get("records", "all") for g in grants}
    scope = None
    if "bound_record" in limits:
        if bound.get("material") != material and not configuration_preview:
            return None
        scope = "本材料被任务绑定时的那条记录" if configuration_preview else "本次任务绑定的记录"
    elif "subject" in limits:
        # The ticket is the bound record; this scope reaches what the ticket is about.
        if configuration_preview:
            scope = "本工单针对的记录"
        elif subject_material == material:
            scope = "本次工单所针对的记录"
        else:
            return None
    elif triggered and bound.get("material") == material:
        scope = "本次候选和可读的正式记录" if reading and proposal_source else "本次触发所关联的记录"
    if "own_authored" in limits:
        return scope + "中由本实例创建的部分" if scope else "本实例创建的记录"
    return scope or "可访问的记录"


def _read_rows(acl, material, grants, scope):
    selected = acl.principal.selected_materials
    if selected is None:
        return [(scope, field_scope(grants))]
    grouped = {}
    for index, ref in enumerate(selected, 1):
        if ref["material"] == material:
            grouped.setdefault(ref["id"], []).append((index, ref))
    rows = []
    for rid, refs in grouped.items():
        filters = list(grants)
        if all("fields" in ref for _, ref in refs):
            filters.append({"fields": sorted({f for _, ref in refs for f in ref["fields"]})})
        fields = field_scope(filters)
        label = rid if path_allowed("id", fields) else f"选材第 {refs[0][0]} 项"
        rows.append((scope + "中的「" + label + "」", fields))
    return rows


def _can_submit(schema, fields):
    if fields is None:
        return True
    if not fields:
        return False
    for key, field in schema.get("domain_fields", {}).items():
        if not field.get("required"):
            continue
        path = "domain." + key
        if not path_allowed(path, fields) and not (
                field["type"] == "object" and any(f.startswith(path + ".") for f in fields)):
            return False
    return True


def _transitions(service, principal, name, schema, grants, proposal_source):
    if not path_allowed("status", field_scope(grants)):
        return []
    if not uses_status_transitions(schema):
        limits = [set(destinations) for grant in grants if (destinations := writable_statuses(grant)) is not None]
        return [(None, status, schema.get("status_requirements", {}).get(status, {}))
                for status in schema.get("status_values", ()) if all(status in limit for limit in limits)]
    completion = service.config.project.get("completion", {})
    possible = []
    for rule in schema.get("status_transitions", ()):
        after = rule["to"]
        if (schema["kind"] == "project_goal" and completion.get("goal") == name
                and after == "complete" and principal.role_id not in completion.get("writer_roles", ())):
            continue
        for before in rule["from"]:
            if proposal_source and before != schema.get("proposal", {}).get("pending"):
                continue
            if all(grant_allows_status(g, schema, before, after) for g in grants):
                possible.append((before, after, schema.get("status_requirements", {}).get(after, {})))
    return possible


def session_access(service, principal, tool_ids, bound, trigger, *, configuration_preview=False, preview_event=None):
    acl = Permissions(service, principal)
    event = preview_event if configuration_preview and preview_event is not None else (
        service._control()["trigger_events"].get(trigger["event_id"], {}) if trigger else {})
    bound = bound or {}
    ticket = None
    if isinstance(bound.get("material"), str) and isinstance(bound.get("id"), str):
        ticket = service.store.get_record(bound["material"], bound["id"])
    subject_material = (subject_ref(ticket) or {}).get("material")
    materials = {}
    for name, schema in service.config.states.items():
        grants = {kind: _grant(acl, kind, name) for kind in ("read", "write", "propose")}
        if not any(grants.values()):
            continue
        try:
            description = service._describe(name, acl)
            actions = description["allowed_actions"]
            board = description.get("board_permissions")
        except ResearchError:
            # Write-only targets can accept a submission without disclosing their schema.
            description = {}
            actions, board = service._material_actions(name, schema, acl)
        disclosed = description.get("domain_fields", {})
        by_operation = description.get("submission_domain_fields", {})
        rows = []
        transitions = []
        proposal_source = (bool(trigger) and bound.get("material") == name
                           and event.get("source_state") == "proposal")
        for kind, categories in (
            ("read", ("get", "query", "export")),
            ("write", ("append", "set_status", "update", "replace", "invalidate", "board")),
            ("propose", ("propose",)),
        ):
            specs = grants[kind]
            if not specs:
                continue
            fields = field_scope(specs)
            scope = _scope(specs, name, bound, trigger, proposal_source, reading=kind == "read",
                           configuration_preview=configuration_preview and not bound,
                           subject_material=subject_material)
            available = [a for a in categories if a in actions and "state." + a in tool_ids]
            if description and "state.describe" in tool_ids and (
                kind == "read" or (not grants["read"] and kind == ("write" if grants["write"] else "propose"))
            ):
                available.append("describe")
            if {"append", "propose"}.intersection(available) and not _can_submit(schema, fields):
                available = [a for a in available if a not in {"append", "propose"}]
            if kind == "propose" and scope is not None:
                scope += ("（只可修订本人绑定的候选）" if any(g.get("records") == "bound_record" for g in specs)
                          else "（可新建候选，也可按版本修订自己的候选）")
            if "append" in available and not board:
                rows.append((["append"], "新增记录", fields, by_operation.get(kind, disclosed)))
                available.remove("append")
            if scope is None:
                continue
            if proposal_source:
                available = [a for a in available if a not in {"replace", "invalidate"}]
            if "set_status" in available:
                transitions = _transitions(service, principal, name, schema, specs, proposal_source)
                if not transitions:
                    available.remove("set_status")
                if not description.get("status_values"):
                    transitions = []
            if not available:
                continue
            selections = _read_rows(acl, name, specs, scope) if kind == "read" else [(scope, fields)]
            for label, paths in selections:
                rows.append((available, label, paths, by_operation.get(kind, disclosed)))
        if not rows:
            continue
        materials[name] = dict(schema=schema, rows=rows, transitions=transitions, board=board)
    return materials, acl
