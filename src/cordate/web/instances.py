"""Bounded workbench reads of local execution instances."""
import json

from cordate.errors import ResearchError
from cordate.state.store import INSTANCE_PRIORITY

CREATED = "coalesce(json_extract(value,'$.created_at'),'')"
CLOSED = "(json_extract(value,'$.status') IS 'closed')"
STANDING = "json_extract(value,'$.slot') IS NOT NULL"
LIMIT = 40
FIELDS = ("role_id", "group_id", "status", "cycles", "step_index", "slot", "created_at")
OPERATOR_FIELDS = ("step_id", "reason", "blocked_reason")
STATUS_LABELS = {"closed":"已结束", "idle":"空闲", "running":"运行中", "prepared":"已准备",
                 "starting":"启动中", "stopping":"停止中", "unknown":"待确认", "blocked":"启动受阻",
                 "admitting":"等待准入", "settling":"结算中"}
# Slots retain 'prepared' until their round settles. The bound execution owns the launch state.
PHASE = """CASE WHEN json_extract(local.value,'$.status')='prepared' THEN coalesce(
    (SELECT json_extract(e.value,'$.status') FROM local AS e WHERE e.namespace='executions'
     AND e.key=json_extract(local.value,'$.current_execution')), 'prepared')
    ELSE json_extract(local.value,'$.status') END"""
BLOCK = "(SELECT json_extract(b.value,'$.message') FROM local AS b WHERE b.namespace='driver_blocks' AND b.key=local.key)"
DISPLAY = f"CASE WHEN {PHASE} IN ('idle','prepared') AND {BLOCK} IS NOT NULL THEN 'blocked' ELSE {PHASE} END"


def current_driver_blocks(store, *, first_only=False):
    sql = f"""SELECT b.key,b.value FROM local AS b JOIN local
              ON local.namespace='instances' AND local.key=b.key
              WHERE b.namespace='driver_blocks' AND {PHASE} NOT IN ('running','starting','closed')"""
    with store.transaction(immediate=False):
        rows = store.db.execute(sql + (" LIMIT 1" if first_only else ""))
        return [{"instance_id": key, **json.loads(error)} for key, error in rows]


def _binding_effort(kind, effort, api_effort):
    if kind in {"pi", "deepseek_harness"}:
        return effort
    if kind == "custom_api":
        return api_effort


def _run_config(node, item, eid, flow_id, groups):
    db = node.store.db
    source = "round"
    if not eid and item["status"] == "closed":
        last = db.execute("""SELECT key FROM local WHERE namespace='executions'
            AND json_extract(value,'$.started_at') IS NOT NULL AND json_extract(value,'$.instance_id')=?
            ORDER BY json_extract(value,'$.started_at') DESC,key DESC LIMIT 1""", (item["instance_id"],)).fetchone()
        eid = last[0] if last else None
        source = "last_round"
    if eid:
        # Project only display fields; the execution record contains credentials, prompts and tool bindings.
        row = db.execute("""SELECT json_extract(value,'$.spec.executor','$.executor_config.kind','$.spec.model',
            '$.spec.reasoning_effort','$.spec.mode','$.spec.flow_id','$.spec.step_id','$.spec.session.action',
            '$.spec.goal_duration_seconds','$.resolved.execution.loop.max_cycles',
            '$.spec.limits.execution_time_limit','$.spec.limits.token_limit'),
            json_extract(value,'$.executor_config.options.reasoning_effort'),
            json_extract(value,'$.executor_config.options.reasoning.effort'),
            json_type(value,'$.resolved.execution.loop.max_cycles'),
            json_type(value,'$.spec.limits.execution_time_limit'),json_type(value,'$.spec.limits.token_limit') FROM local
            WHERE namespace='executions' AND key=? AND json_type(value,'$.spec')='object'""", (eid,)).fetchone()
        if row:
            keys = ("executor","executor_kind","model","reasoning_effort","mode","flow_id","step_id","session",
                    "goal_duration_seconds","max_cycles","time_limit","token_limit")
            config = dict(zip(keys, json.loads(row[0])))
            if (config["executor"] or "").startswith("host:"):
                config.update(executor="host",executor_kind="host")
            config["reasoning_effort"] = config["reasoning_effort"] or _binding_effort(config["executor_kind"],row[1],row[2])
            for key, field_type in zip(("max_cycles","time_limit","token_limit"), row[3:]):
                if field_type is None:
                    del config[key]
            return {"source":source, **config}
    gid = item["group_id"]
    group = node.config.groups.get(gid)
    if not group or group["character"] != item["role_id"]:
        return None
    key = (gid, flow_id, item["step_index"])
    if key not in groups:
        resolved = node.config.resolve(gid)
        if resolved["flow_id"] and resolved["flow_id"] == flow_id:
            steps = node.config.flows[flow_id]["steps"]
            index = item["step_index"] or 0
            if 0 < index < len(steps):
                resolved = node.config.resolve(gid, steps[index]["id"])
        executor = resolved["executor"]
        host = node.config.deployment.get("execution_source") == "host"
        limits = resolved["limits"]["round"]
        binding = {} if host else node.config.raw["executors"].get(executor,{})
        options = binding.get("options",{})
        kind = "host" if host else binding.get("kind")
        reasoning = options.get("reasoning")
        effort = resolved["reasoning_effort"] or _binding_effort(
            kind, options.get("reasoning_effort"), reasoning.get("effort") if isinstance(reasoning,dict) else None)
        groups[key] = {**{k:resolved[k] for k in ("model","mode","flow_id","step_id","goal_duration_seconds")},
                       "source":"group","executor":"host" if host else executor,
                       "executor_kind":kind, "reasoning_effort":effort,
                       "session":resolved["session"].get("action"),
                       "max_cycles":resolved["execution"].get("loop",{}).get("max_cycles"),
                       "time_limit":limits["execution_time_limit"], "token_limit":limits["token_limit"]}
    return groups[key]


def _item(row, node, groups, operator):
    value = dict(row)
    value["task_ref"] = json.loads(value["task_ref"])
    if value.get("driver_block") is not None and value["display_status"] == "blocked":
        value["blocked_reason"] = value["driver_block"]
    value.pop("driver_block", None)
    if operator:
        value["runtime_config"] = _run_config(node,value,value.pop("run_id"),value.pop("flow_id"),groups)
    return value


def instance_page(node, scope, q, before, before_id, selected, *, operator, before_rank=None):
    if (before is None) != (before_id is None):
        raise ResearchError("invalid_cursor", "Instance cursor needs both time and id")
    if before_rank is not None and (before is None or scope == "standing" or before_rank not in (0,1,2)):
        raise ResearchError("invalid_cursor", "Unexpected instance priority")
    if before is not None and scope != "standing" and before_rank is None:
        raise ResearchError("invalid_cursor", "Instance cursor needs the priority of the last item")
    if scope == "standing":
        condition, index = STANDING, "local_slot_pages"
    else:
        condition, index = CLOSED + ("=1" if scope == "closed" else "=0"), "local_instance_directory"
    where = ["namespace='instances'", condition]
    args = []
    term = q.strip().lower()
    if term:
        fields = ["key", "json_extract(value,'$.role_id')", "json_extract(value,'$.group_id')", DISPLAY]
        matches = [f"instr(lower({field}),?)" for field in fields]
        args.extend([term] * len(fields))
        roles = [key for key, role in node.config.characters.items() if term in (role.get("name") or key).lower()]
        if roles:
            matches.append("json_extract(value,'$.role_id') IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(roles))
        name, separator, number = term.rpartition("-")
        if separator and name and number.isascii() and number.isdigit() and len(number) <= 18:
            role_ids = [key for key, role in node.config.characters.items()
                        if name in (key.lower(), (role.get("name") or key).lower())]
            matches.append("key IN (SELECT instance_id FROM instance_numbers WHERE number=? "
                           "AND role_id IN (SELECT value FROM json_each(?)))")
            args.extend([int(number), json.dumps([*role_ids, name])])
        statuses = [status for status,label in STATUS_LABELS.items() if term in label]
        if statuses:
            matches.append(f"{DISPLAY} IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(statuses))
        where.append("(" + " OR ".join(matches) + ")")
    fields = FIELDS + (OPERATOR_FIELDS if operator else ())
    projection = ["key AS instance_id", "json_quote(json_extract(value,'$.task_ref')) AS task_ref"]
    projection.append("(SELECT number FROM instance_numbers WHERE instance_id=local.key) AS instance_number")
    projection.append(f"{DISPLAY} AS display_status")
    if operator:
        projection.append(f"{BLOCK} AS driver_block")
        projection.extend(["json_extract(value,'$.current_execution') AS run_id","json_extract(value,'$.flow_id') AS flow_id"])
    projection.extend(f"json_extract(value,'$.{field}') AS {field}" for field in fields)
    select = "SELECT " + ",".join(projection) + " FROM local"
    sql = f"{select} INDEXED BY {index} WHERE " + " AND ".join(where)
    order = f" ORDER BY {CREATED} DESC,key DESC LIMIT ?"
    db = node.store.db
    with node.store.transaction(immediate=False):
        # Each priority has its own ordered index range. Separate seeks on
        # timestamp and key avoid revisiting an entire group of tied timestamps.
        ranks = (None,) if scope == "standing" else range(before_rank or 0, 3)
        rows = []
        for rank in ranks:
            base = sql if rank is None else sql + f" AND ({INSTANCE_PRIORITY})=?"
            values = args if rank is None else [*args, rank]
            remainder = LIMIT + 1 - len(rows)
            if before is not None and rank == before_rank:
                tied = db.execute(base + f" AND {CREATED}=? AND key<?" + order,
                                  [*values,before,before_id,remainder]).fetchall()
                rows.extend((rank,row) for row in tied)
                remainder -= len(tied)
                base += f" AND {CREATED}<?"
                values = [*values,before]
            if remainder:
                page = db.execute(base + order, [*values,remainder])
                rows.extend((rank,row) for row in page)
            if len(rows)>LIMIT:
                break
        groups = {}
        items = [_item(row,node,groups,operator) for _,row in rows[:LIMIT]]
        pinned = None
        if selected and all(r["instance_id"] != selected for r in items):
            allowed = "namespace='instances'" if operator else f"namespace='instances' AND {condition}"
            row = db.execute(f"{select} WHERE {allowed} AND key=?", (selected,)).fetchone()
            if row:
                pinned = _item(row,node,groups,operator)
        total = None
        if scope == "standing":
            total = db.execute(f"SELECT COUNT(*) FROM local INDEXED BY local_slot_pages WHERE namespace='instances' AND {STANDING}").fetchone()[0]
    cursor = {"before":items[-1]["created_at"] or "", "before_id":items[-1]["instance_id"]} if len(rows)>LIMIT else None
    if cursor and scope != "standing":
        cursor["before_rank"] = rows[LIMIT-1][0]
    return {"items":items,"next":cursor,"selected":pinned,"standing_count":total}
