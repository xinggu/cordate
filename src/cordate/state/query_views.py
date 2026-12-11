"""Read-only projections over confirmed operations and existing trigger slots."""

from datetime import datetime, timezone
import heapq
import json

from cordate.config.loader import business_path
from cordate.errors import ResearchError
from cordate.models import Principal
from cordate.util import digest, get_path, new_id
from . import boards
from .permissions import project_fields
from .querying import RecordFilter
from .triggers import rule_enabled, slot_key, slot_label, task_result_matches


HISTORY = {
    "actor": "updated_by",
    "time": "updated_at",
    "action": "id",
    "operation_id": "id",
    "reason": "status_note.reason",
}
PENDING = {
    "role": "id",
    "instance": "id",
    "node": "id",
    "slot": "id",
    "event_id": "id",
    "trigger": "id",
}


def invalid(message):
    raise ResearchError("invalid_query", message)


def public_arguments(args, schema):
    view = args.get("view", "records")
    if view not in ("records", "history", "pending"):
        invalid("view 应为 records、history 或 pending")
    reserved = HISTORY if view == "history" else PENDING if view == "pending" else ()

    def path(key):
        return business_path(schema, key, reserved)

    result = dict(args)
    if isinstance(args.get("fields"), list):
        result["fields"] = [path(k) for k in args["fields"]]
    for key in ("where", "filter"):
        if isinstance(args.get(key), dict):
            translated = {path(k): v for k, v in args[key].items()}
            if len(translated) != len(args[key]):
                invalid("请只填写一次同一字段的筛选条件")
            result[key] = translated
    for key in ("sort", "order_by"):
        order = args.get(key)
        if isinstance(order, str):
            desc = order.startswith("-")
            result[key] = [
                {
                    "field": path(order[1:] if desc else order),
                    "direction": "desc" if desc else "asc",
                }
            ]
        elif isinstance(order, list):
            result[key] = [
                {**s, "field": path(s["field"])}
                if isinstance(s, dict) and "field" in s
                else s
                for s in order
            ]
    return result


def _record(reader, acl, material, rid, include_void):
    record = reader.store.get_record(material, rid, acl.owner(material))
    if (
        not record
        or record.get("board_removed")
        or record.get("board_anchor")
        or record["record_state"] == "void"
        and not include_void
    ):
        return None
    visible = acl.read(material, record)
    if "id" not in visible:
        return None
    return record, visible


def _operation(reader, acl, material, locator, include_void, stored=None):
    op, rid = locator
    entry = stored if stored is not None else reader.store.operation(op)
    if not entry:
        return None
    c, receipt = entry["command"], entry["receipt"]
    if (
        not receipt
        or receipt.get("status") != "committed"
        or receipt.get("operation_id") != op
        or c.get("kind") != "state"
        or c["args"].get("material") != material
        or c.get("owner") != acl.owner(material)
    ):
        return None
    args, action = c["args"], c["action"]
    targets = receipt.get("result", {}).get("record_ids", ())
    if rid not in targets and not (action == "replace" and args.get("id") == rid):
        return None
    current = _record(reader, acl, material, rid, include_void)
    if current is None:
        return None
    source, visible = current
    # Past post bodies have their own board-version access policy.
    schema = acl.definition(material)
    if schema["kind"] == "message_board" and source.get("board_version", 1) > 1:
        version = receipt.get("result", {}).get("board_version", 1)
        if version < source["board_version"]:
            boards.previous(reader, acl, material, source, version)
    historical = {
        k: source[k]
        for k in ("id", "record_type", "record_state", "author", "created_at")
        if k in source
    }
    if schema.get("proposal") and (
        action == "propose"
        or action == "set_status"
        and args.get("status")
        in [schema.get("initial_status"), *schema["proposal"]["returned"]]
    ):
        historical["record_state"] = "proposal"
        # A bound independent reviewer sees only the submitted revision.
        grant = (
            reader._control()["executions"].get(acl.principal.execution_id)
            if acl.principal.execution_id
            else None
        )
        if grant and grant.get("trigger") and not acl.own_proposal(source):
            return None
    changed = args.get("entry") or args.get("replacement") or args.get("patch") or {}
    domain = changed.get("domain", {}) if isinstance(changed, dict) else {}
    if action == "update":
        domain = args["fields"]
    if action == "board":
        domain = args.get("domain", {})
    if action == "replace" and rid == args.get("id"):
        domain = {}
    historical.update(
        domain={k: v for k, v in domain.items() if k in schema["domain_fields"]},
        updated_at=c["time"],
        updated_by=reader._author(Principal.from_dict(c["principal"])),
    )
    if action == "set_status":
        historical["status"] = args["status"]
        historical["status_note"] = (
            {"reason": args["reason"]} if "reason" in args else {}
        )
    data = acl.read(material, historical)
    if (
        "id" not in data
        or action == "invalidate"
        and "record_state" not in data
        or action == "set_status"
        and "status" not in data
        or action in ("update", "append", "propose", "replace")
        and historical["domain"]
        and not data.get("domain")
    ):
        return None
    result = {"id": rid, "operation_id": op, "action": action}
    for src, dst in (
        ("updated_by", "actor"),
        ("updated_at", "time"),
        ("domain", "domain"),
        ("status", "status"),
    ):
        if src in data and data[src] != {}:
            result[dst] = data[src]
    if "reason" in data.get("status_note", {}):
        result["reason"] = data["status_note"]["reason"]
    return result


def _history(reader, acl, args, ordering, descending, work):
    material = args["material"]
    sql = """SELECT id,command,receipt FROM operations WHERE json_extract(command,'$.kind')='state'
           AND json_extract(receipt,'$.status')='committed' AND json_extract(command,'$.args.material')=?
           AND json_extract(command,'$.owner')=?"""
    params = [material, acl.owner(material)]
    time_filter = args.get("where", {}).get("time")
    if isinstance(time_filter, dict):
        for op, symbol in (("lt", "<"), ("lte", "<="), ("gt", ">"), ("gte", ">=")):
            if isinstance(time_filter.get(op), str):
                sql += " AND json_extract(command,'$.time') " + symbol + " ?"
                params.append(time_filter[op])
    record_id = args.get("where", {}).get("id")
    if (
        not isinstance(record_id, str)
        and not acl.principal.admin
        and acl.principal.execution_id
    ):
        grant = reader._control()["executions"].get(acl.principal.execution_id) or {}
        bound = grant.get("task_ref") or {}
        if (
            grant.get("trigger")
            and bound.get("material") == material
            and not reader.config.states[material].get("proposal")
        ):
            record_id = bound["id"]
    if isinstance(record_id, str):
        sql += " AND (json_extract(receipt,'$.result.record_ids[0]')=? OR json_extract(command,'$.args.id')=?)"
        params.extend([record_id, record_id])
    for field, expr in (
        ("actor.role_id", "json_extract(command,'$.principal.role_id')"),
        ("action", "json_extract(command,'$.action')"),
    ):
        value = args.get("where", {}).get(field)
        if isinstance(value, str):
            sql += " AND " + expr + "=?"
            params.append(value)
    order = "DESC" if descending else "ASC"
    sql += (
        f" ORDER BY json_extract(command,'$.time') {order},id {order}"
        if ordering == "time"
        else f" ORDER BY id {order}"
    )
    for op, command, encoded in reader.store.db.execute(sql, params):
        work.check()
        c = json.loads(command)
        receipt = reader.store._receipt(op, encoded)
        targets = list(receipt.get("result", {}).get("record_ids", ()))
        if c["action"] == "replace" and c["args"].get("id") not in targets:
            targets.append(c["args"]["id"])
        for rid in targets:
            yield (op, rid), {"command": c, "receipt": receipt}


def _slot(reader, acl, material, locator, include_void, existing=None):
    event_id, role, index = locator
    control = reader._control()
    event = existing or control["trigger_events"].get(event_id)
    if (
        not rule_enabled(reader.config, event)
        or event["source"]["material"] != material
        or index >= event["roles"].get(role, 0)
        or slot_label(role, index) in event["closed"]
        or slot_label(role, index) in event.get("results", {})
        or event.get("resolution")
    ):
        return None
    found = _record(reader, acl, material, event["source"]["id"], include_void)
    if not found or found[0]["record_state"] != event["source_state"]:
        return None
    record, visible = found
    execution = (
        control["executions"].get(acl.principal.execution_id)
        if acl.principal.execution_id
        else None
    )
    if (
        execution
        and execution.get("trigger")
        and execution.get("task_ref", {}) == event["source"]
    ):
        bound = execution["trigger"]
        if (bound["event_id"], acl.principal.role_id, bound["index"]) != (
            event_id,
            role,
            index,
        ):
            return None
    rule = reader.config.triggers[event["trigger_id"]]
    acl.check_query_paths(material, rule.get("where", {}).keys())
    absent = object()
    if any(get_path(visible, k, absent) is absent for k in rule.get("where", {})):
        return None
    claim = control["claims"].get(slot_key(event_id, role, index))
    complete = {} if "result" in rule else reader.config.characters[role].get("task_completion", {})
    if not claim and complete.get("material", material) == material and complete:
        field = "domain." + complete["field"] if "field" in complete else "status"
        checked = [field]
        if complete.get("writer_roles"):
            checked.append(
                "updated_by.role_id"
                if "field" in complete
                else "status_note.author.role_id"
            )
        acl.check_query_paths(material, checked)
        # A projection may hide a field on this selected record specifically.
        missing = object()
        if (
            get_path(record, field, missing) is not missing
            and get_path(visible, field, missing) is missing
        ):
            return None
        if task_result_matches(record, complete):
            return None
    row = {
        **visible,
        "event_id": event_id,
        "slot": index,
        "role": role,
        "trigger": event["trigger_id"],
    }
    if claim:
        row.update(instance=claim["instance_id"], node=claim["node_id"])
    return row


def _pending(reader, acl, args, ordering, descending, work):
    material = args["material"]
    if acl.owner(material) != "shared":
        return
    role = args.get("where", {}).get("role")
    sql = """SELECT o.source_time,o.event_key,o.role,s.value FROM open_trigger_roles o
           JOIN shared s ON s.key=o.event_key WHERE o.material=? AND o.source_time IS NOT NULL"""
    params = [material]
    if isinstance(role, str):
        sql += " AND o.role=?"
        params.append(role)
    order = "DESC" if descending else "ASC"
    prefix = f"o.source_time {order}," if ordering == "created_at" else ""
    sql += f" ORDER BY {prefix}o.event_key {order},o.role {order}"
    live = (
        (t, k, r, json.loads(s)) for t, k, r, s in reader.store.db.execute(sql, params)
    )
    events = reader._control()["trigger_events"]
    legacy = []
    for e in events.inline.values():
        if e["source"]["material"] != material:
            continue
        row = reader.store.get_record(material, e["source"]["id"])
        if row:
            for r in e["roles"]:
                if not isinstance(role, str) or r == role:
                    legacy.append(
                        (row.get("created_at", ""), events.prefix + e["id"], r, e)
                    )
    key_fn = (lambda x: x[:3]) if ordering == "created_at" else (lambda x: x[1:3])
    for _, _, r, event in heapq.merge(
        live,
        sorted(legacy, key=key_fn, reverse=descending),
        key=key_fn,
        reverse=descending,
    ):
        work.check()
        for idx in range(event["roles"][r]):
            label = slot_label(r, idx)
            if label not in event["closed"] and label not in event.get("results", {}):
                yield (event["id"], r, idx), event


def page(reader, args, acl, work):
    material, view = args["material"], args["view"]
    if "relation" in args or "thread_ref" in args:
        invalid("图遍历和主题查询仅适用于记录")
    where = args.get("where", {})
    if not isinstance(where, dict):
        invalid("filter 必须是对象")
    fields = args.get("fields")
    if fields is not None and (
        not isinstance(fields, list) or not all(isinstance(k, str) for k in fields)
    ):
        invalid("fields 必须是字段名列表")
    history = view == "history"
    aliases = HISTORY if history else PENDING
    clock = "time" if history else "created_at"
    default = "desc" if history else "asc"
    stable = "operation_id" if history else "event_id"
    default_field = clock
    if "sort" not in args:
        try:
            acl.check_query_paths(material, [aliases.get(clock, clock)])
        except ResearchError as exc:
            if exc.code != "permission_denied":
                raise
            default_field = stable
    sort = args.get("sort", [{"field": default_field, "direction": default}])
    if not (
        isinstance(sort, list)
        and len(sort) == 1
        and isinstance(sort[0], dict)
        and set(sort[0]) == {"field", "direction"}
        and sort[0]["field"] in (clock, stable)
        and sort[0]["direction"] in ("asc", "desc")
    ):
        invalid(f"此视图可按 {clock} 或 {stable} 排序")
    ordering = sort[0]["field"]

    def permission_path(path):
        if not isinstance(path, str):
            invalid("筛选字段须为字符串")
        root, sep, rest = path.partition(".")
        return aliases.get(root, root) + sep + rest

    acl.check_query_paths(material, ["id", *(permission_path(k) for k in where)])
    acl.check_query_paths(material, [permission_path(ordering)])
    owner = acl.owner(material)
    auth = digest(
        [
            acl.principal.to_dict(),
            reader.common_version,
            boards.epoch(reader, material, owner),
        ]
    )
    signature = digest({k: v for k, v in args.items() if k not in ("limit", "cursor")})
    limit = args.get("limit", 100)
    if type(limit) is not int or not 1 <= limit <= 1000:
        invalid("limit 必须为 1 到 1000")
    cursor = args.get("cursor")
    if cursor:
        meta = reader.store.get_local("query_cursors", cursor)
        if not meta or meta.get("building") or reader.store.cursor_clock.expired(meta):
            raise ResearchError("cursor_expired", "请重新查询")
        if (
            meta["auth"] != auth
            or meta["signature"] != signature
            or meta["owner"] != owner
        ):
            raise ResearchError("invalid_cursor", "查询或权限已变化")
        snapshot, offset, count = meta["snapshot"], meta["offset"], meta["count"]
        as_of = datetime.fromisoformat(meta["as_of"])
        lease = {k: meta[k] for k in ("expires", "issued", "clock", "deadline")}
    else:
        snapshot, offset, count = new_id("query"), 0, 0
        as_of = datetime.now(timezone.utc)
        lease = reader.store.cursor_clock.lease(reader._query_ttl)

    def metadata(start):
        return {
            "snapshot": snapshot,
            "offset": start,
            "count": count,
            "auth": auth,
            "signature": signature,
            "owner": owner,
            "as_of": as_of.isoformat(),
            **lease,
        }

    select = RecordFilter(where, as_of=as_of)
    get = _operation if history else _slot
    scan = _history if history else _pending

    def visible(locator, stored):
        try:
            return get(
                reader,
                acl,
                material,
                locator,
                args.get("include_void", history),
                stored,
            )
        except ResearchError as exc:
            if exc.code not in (
                "permission_denied",
                "not_found_or_not_visible",
                "material_not_selected",
            ):
                raise
            return None

    items = []
    if cursor:
        for entry in reader.store.iter_query_page(snapshot, offset, limit):
            work.check()
            row = visible(entry["locator"], None)
            if row and ordering in row and select.matches(row):
                items.append(project_fields(row, [fields]))
    else:
        for locator, stored in scan(
            reader, acl, args, ordering, sort[0]["direction"] == "desc", work
        ):
            row = visible(locator, stored)
            if not row or ordering not in row or not select.matches(row):
                continue
            if count < limit:
                items.append(project_fields(row, [fields]))
            else:
                work.pin(
                    snapshot,
                    count,
                    material,
                    owner,
                    {"id": row["id"], "_revision": 0, "locator": locator},
                    {**metadata(limit), "building": True},
                )
            count += 1
        work.flush()
    result = {"items": items, "next_cursor": None}
    if offset + limit < count:
        start = offset + limit
        token = "cursor_" + digest([snapshot, start])[:32]
        work.next_cursor = (token, metadata(start))
        result["next_cursor"] = token
    return result
