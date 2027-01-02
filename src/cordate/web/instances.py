"""Bounded workbench reads of local execution instances."""
import json

from cordate.errors import ResearchError
from cordate.state.store import INSTANCE_PRIORITY
from cordate.task_center import encode_task_id
from .read_tasks import cancellable_sql

CREATED = "coalesce(json_extract(value,'$.created_at'),'')"
CLOSED = "(json_extract(value,'$.status') IS 'closed')"
STANDING = "json_extract(value,'$.slot') IS NOT NULL"
LIMIT = 40
FIELDS = ("role_id", "group_id", "status", "cycles", "step_index", "slot", "created_at", "next_run_at")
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
            '$.spec.goal_duration_seconds','$.spec.environment',
            '$.spec.limits.execution_time_limit','$.spec.limits.token_limit'),
            json_extract(value,'$.executor_config.options.reasoning_effort'),
            json_extract(value,'$.executor_config.options.reasoning.effort'),
            json_extract(value,'$.resolved.execution.loop'),
            json_type(value,'$.spec.limits.execution_time_limit'),json_type(value,'$.spec.limits.token_limit') FROM local
            WHERE namespace='executions' AND key=? AND json_type(value,'$.spec')='object'""", (eid,)).fetchone()
        if row:
            keys = ("executor","executor_kind","model","reasoning_effort","mode","flow_id","step_id","session",
                    "goal_duration_seconds","environment","time_limit","token_limit")
            config = dict(zip(keys, json.loads(row[0])))
            config["environment"] = config.get("environment") or "isolated"
            loop = json.loads(row[3]) if row[3] else {}
            if (config["executor"] or "").startswith("host:"):
                config.update(executor="host",executor_kind="host")
            config["reasoning_effort"] = config["reasoning_effort"] or _binding_effort(config["executor_kind"],row[1],row[2])
            if "max_cycles" in loop:
                config["max_cycles"] = loop["max_cycles"]
            if loop.get("interval_seconds") is not None:
                config["interval_seconds"] = loop["interval_seconds"]
            if loop.get("daily_at"):
                config["daily_at"] = loop["daily_at"]
            if loop.get("timezone"):
                config["timezone"] = loop["timezone"]
            for key, field_type in zip(("time_limit","token_limit"), row[4:]):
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
        loop = resolved["execution"].get("loop", {})
        groups[key] = {**{k:resolved[k] for k in ("model","mode","flow_id","step_id","goal_duration_seconds")},
                       "source":"group","executor":"host" if host else executor,
                       "executor_kind":kind, "reasoning_effort":effort,
                       "session":resolved["session"].get("action"),
                       "environment":resolved["execution"].get("environment","isolated"),
                       "max_cycles":loop.get("max_cycles"),
                       "time_limit":limits["execution_time_limit"], "token_limit":limits["token_limit"]}
        if loop.get("interval_seconds") is not None:
            groups[key]["interval_seconds"] = loop["interval_seconds"]
        if loop.get("daily_at"):
            groups[key]["daily_at"] = loop["daily_at"]
        if loop.get("timezone"):
            groups[key]["timezone"] = loop["timezone"]
    return groups[key]


def _task_preview(node, task_ref, *, operator, cache):
    if not isinstance(task_ref, dict):
        return None
    mat = task_ref.get("material")
    rid = task_ref.get("id")
    if not isinstance(mat, str) or not mat or not isinstance(rid, str) or not rid:
        return None
    key = (mat, rid)
    if key in cache:
        return cache[key]
    schema = node.config.states.get(mat)
    if not isinstance(schema, dict) or schema.get("scope", "shared") != "shared":
        cache[key] = None
        return None
    if not operator and schema.get("show_in_web", True) is False:
        cache[key] = None
        return None
    record = node.store.get_record(mat, rid)
    if not isinstance(record, dict):
        cache[key] = None
        return None
    domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
    wf_kind = domain.get("kind") if isinstance(domain.get("kind"), str) and domain.get("kind") else None
    raw = getattr(node.config, "raw", None)
    task_spec = raw.get("tasks") if isinstance(raw, dict) else None
    contract_type = None
    if isinstance(task_spec, dict) and task_spec.get("material") == mat:
        types = task_spec.get("types")
        if isinstance(types, dict):
            value = types.get(wf_kind)
            contract_type = value if isinstance(value, dict) else None
    title = None
    for field in ("title", "goal", "task", "question", "statement", "body", "name", "summary", "description"):
        val = domain.get(field)
        if isinstance(val, str) and val.strip():
            title = " ".join(val.split())[:120]
            break
    if not title and contract_type is not None:
        type_title = contract_type.get("title")
        label = (
            type_title.strip()
            if isinstance(type_title, str) and type_title.strip()
            else (wf_kind or schema.get("name") or mat)
        )
        target = domain.get("target")
        suffix = (
            " ".join(target.split())
            if isinstance(target, str) and target.strip()
            else rid
        )
        title = f"{label} · {suffix}"[:120]
    if not title and wf_kind:
        sub = domain.get("subject") if isinstance(domain.get("subject"), dict) else None
        sub_title = None
        if sub and isinstance(sub.get("material"), str) and isinstance(sub.get("id"), str):
            sub_schema = node.config.states.get(sub["material"])
            if isinstance(sub_schema, dict) and sub_schema.get("scope", "shared") == "shared" and (
                operator or sub_schema.get("show_in_web", True) is not False
            ):
                sub_rec = node.store.get_record(sub["material"], sub["id"])
                sub_dom = (sub_rec or {}).get("domain") if isinstance(sub_rec, dict) else None
                if isinstance(sub_dom, dict):
                    for field in ("title", "name", "body", "summary"):
                        v = sub_dom.get(field)
                        if isinstance(v, str) and v.strip():
                            sub_title = " ".join(v.split())[:80]
                            break
        title = f"{wf_kind} · {sub_title}" if sub_title else wf_kind
    if not title:
        title = f"{schema.get('name') or mat} · {rid}"
    info = {
        "task_id": encode_task_id(mat, rid),
        "task_material": mat,
        "task_record_id": rid,
        "task_title": title,
        "task_kind": wf_kind,
    }
    cache[key] = info
    return info


def _item(row, node, groups, operator, task_cache=None):
    value = dict(row)
    value["task_ref"] = json.loads(value["task_ref"])
    if value.get("driver_block") is not None and value["display_status"] == "blocked":
        value["blocked_reason"] = value["driver_block"]
    value.pop("driver_block", None)
    if operator:
        value["runtime_config"] = _run_config(node,value,value.pop("run_id"),value.pop("flow_id"),groups)
    preview = _task_preview(node, value.get("task_ref"), operator=operator, cache=task_cache if task_cache is not None else {})
    if preview:
        value["task_preview"] = preview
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
        task_cache = {}
        items = [_item(row,node,groups,operator,task_cache) for _,row in rows[:LIMIT]]
        pinned = None
        if selected and all(r["instance_id"] != selected for r in items):
            allowed = "namespace='instances'" if operator else f"namespace='instances' AND {condition}"
            row = db.execute(f"{select} WHERE {allowed} AND key=?", (selected,)).fetchone()
            if row:
                pinned = _item(row,node,groups,operator,task_cache)
        total = None
        if scope == "standing":
            total = db.execute(f"SELECT COUNT(*) FROM local INDEXED BY local_slot_pages WHERE namespace='instances' AND {STANDING}").fetchone()[0]
    cursor = {"before":items[-1]["created_at"] or "", "before_id":items[-1]["instance_id"]} if len(rows)>LIMIT else None
    if cursor and scope != "standing":
        cursor["before_rank"] = rows[LIMIT-1][0]
    return {"items":items,"next":cursor,"selected":pinned,"standing_count":total}


_ACTIVE_DISPLAY_STATES = frozenset({"running", "starting", "admitting", "settling"})
_MAX_BUCKET_INSTANCES = 50


def _group_display_config(node, gid):
    group = node.config.groups.get(gid)
    if not group:
        return None
    capacity_mode = "standing" if "count" in group else "trigger"
    configured_capacity = group.get("count") if capacity_mode == "standing" else group.get("max_concurrent")
    try:
        resolved = node.config.resolve(gid)
    except ResearchError:
        return {
            "group_id": gid,
            "capacity_mode": capacity_mode,
            "configured_capacity": configured_capacity,
            "executor": None,
            "executor_kind": None,
            "model": None,
            "reasoning_effort": None,
            "mode": None,
            "flow_id": None,
            "step_id": None,
            "source": "group",
        }
    executor = resolved["executor"]
    host = node.config.deployment.get("execution_source") == "host"
    binding = {} if host else node.config.raw.get("executors", {}).get(executor, {})
    options = binding.get("options", {})
    kind = "host" if host else binding.get("kind")
    reasoning = options.get("reasoning")
    effort = resolved["reasoning_effort"] or _binding_effort(
        kind, options.get("reasoning_effort"), reasoning.get("effort") if isinstance(reasoning, dict) else None
    )
    return {
        "group_id": gid,
        "capacity_mode": capacity_mode,
        "configured_capacity": configured_capacity,
        "executor": "host" if host else executor,
        "executor_kind": kind,
        "model": resolved["model"],
        "reasoning_effort": effort,
        "mode": resolved["mode"],
        "flow_id": resolved["flow_id"],
        "step_id": resolved["step_id"],
        "source": "group",
    }


def _config_key(cfg):
    return (
        cfg.get("group_id") or "",
        cfg.get("capacity_mode") or "",
        cfg.get("executor") or "",
        cfg.get("executor_kind") or "",
        cfg.get("model") or "",
        cfg.get("reasoning_effort") or "",
        cfg.get("mode") or "",
        cfg.get("flow_id") or "",
    )


def _new_config_bucket(cfg):
    return {
        "group_id": cfg.get("group_id"),
        "capacity_mode": cfg.get("capacity_mode") or "standing",
        "configured_capacity": cfg.get("configured_capacity"),
        "executor": cfg.get("executor"),
        "executor_kind": cfg.get("executor_kind"),
        "model": cfg.get("model"),
        "reasoning_effort": cfg.get("reasoning_effort"),
        "mode": cfg.get("mode"),
        "flow_id": cfg.get("flow_id"),
        "step_id": cfg.get("step_id"),
        "source": cfg.get("source") or "unknown",
        "count": 0,
        "standing_count": 0,
        "triggered_count": 0,
        "running_count": 0,
        "active_count": 0,
        "idle_count": 0,
        "blocked_count": 0,
        "by_status": {},
        "instances": [],
        "instances_truncated": False,
    }


def _new_role_entry(role_id, name):
    return {
        "role_id": role_id,
        "name": name,
        "total": 0,
        "standing_count": 0,
        "triggered_count": 0,
        "running_count": 0,
        "active_count": 0,
        "idle_count": 0,
        "blocked_count": 0,
        "configured_standing": 0,
        "configured_trigger_capacity": 0,
        "by_status": {},
        "_buckets": {},
    }


def instance_overview(node, *, operator=False):
    """Aggregate current live instances (standing + active triggered) by role and configuration."""
    roles = {}
    for role_id, role in node.config.characters.items():
        roles[role_id] = _new_role_entry(role_id, role.get("name") or role_id)

    for gid, group in node.config.groups.items():
        role_id = group.get("character")
        if not role_id:
            continue
        entry = roles.get(role_id)
        if entry is None:
            entry = _new_role_entry(role_id, role_id)
            roles[role_id] = entry
        cfg = _group_display_config(node, gid)
        if not cfg:
            continue
        cap = cfg["configured_capacity"]
        if cfg["capacity_mode"] == "standing" and isinstance(cap, int):
            entry["configured_standing"] += cap
        elif cfg["capacity_mode"] == "trigger" and isinstance(cap, int):
            entry["configured_trigger_capacity"] += cap
        key = _config_key(cfg)
        if key not in entry["_buckets"]:
            entry["_buckets"][key] = _new_config_bucket(cfg)

    sql = f"""SELECT
        key AS instance_id,
        (SELECT number FROM instance_numbers WHERE instance_id=local.key) AS instance_number,
        {DISPLAY} AS display_status,
        {BLOCK} AS driver_block,
        json_extract(value,'$.current_execution') AS run_id,
        json_extract(value,'$.flow_id') AS flow_id,
        json_extract(value,'$.role_id') AS role_id,
        json_extract(value,'$.group_id') AS group_id,
        json_extract(value,'$.status') AS status,
        json_extract(value,'$.cycles') AS cycles,
        json_extract(value,'$.step_index') AS step_index,
        json_extract(value,'$.step_id') AS step_id,
        json_extract(value,'$.slot') AS slot,
        json_quote(json_extract(value,'$.task_ref')) AS task_ref
        FROM local
        WHERE namespace='instances' AND {CLOSED}=0
        ORDER BY {INSTANCE_PRIORITY} ASC, {CREATED} DESC, key DESC"""

    db = node.store.db
    with node.store.transaction(immediate=False), cancellable_sql(db):
        rows = db.execute(sql).fetchall()
        group_cache = {}
        task_cache = {}
        for row in rows:
            item = dict(row)
            role_id = item.get("role_id") or item.get("group_id") or "unknown"
            entry = roles.get(role_id)
            if entry is None:
                entry = _new_role_entry(role_id, role_id)
                roles[role_id] = entry

            display_status = item.get("display_status") or item.get("status") or "unknown"
            is_standing = item.get("slot") is not None
            capacity_mode = "standing" if is_standing else "trigger"
            run_cfg = None
            try:
                run_cfg = _run_config(node, item, item.get("run_id"), item.get("flow_id"), group_cache)
            except ResearchError:
                run_cfg = None

            gid = item.get("group_id")
            group_def = node.config.groups.get(gid) if gid else None
            configured_capacity = None
            if group_def:
                if capacity_mode == "standing" and "count" in group_def:
                    configured_capacity = group_def.get("count")
                elif capacity_mode == "trigger" and "max_concurrent" in group_def:
                    configured_capacity = group_def.get("max_concurrent")

            cfg = {
                "group_id": gid,
                "capacity_mode": capacity_mode,
                "configured_capacity": configured_capacity,
                "executor": run_cfg.get("executor") if run_cfg else None,
                "executor_kind": run_cfg.get("executor_kind") if run_cfg else None,
                "model": run_cfg.get("model") if run_cfg else None,
                "reasoning_effort": run_cfg.get("reasoning_effort") if run_cfg else None,
                "mode": run_cfg.get("mode") if run_cfg else None,
                "flow_id": run_cfg.get("flow_id") if run_cfg else item.get("flow_id"),
                "step_id": (run_cfg.get("step_id") if run_cfg else None) or item.get("step_id"),
                "source": run_cfg.get("source") if run_cfg else "unknown",
            }
            key = _config_key(cfg)
            bucket = entry["_buckets"].get(key)
            if bucket is None:
                bucket = _new_config_bucket(cfg)
                entry["_buckets"][key] = bucket

            for target in (entry, bucket):
                if "total" in target:
                    target["total"] += 1
                else:
                    target["count"] += 1
                if is_standing:
                    target["standing_count"] += 1
                else:
                    target["triggered_count"] += 1
                if display_status == "running":
                    target["running_count"] += 1
                if display_status in _ACTIVE_DISPLAY_STATES:
                    target["active_count"] += 1
                if display_status == "idle":
                    target["idle_count"] += 1
                if display_status == "blocked":
                    target["blocked_count"] += 1
                target["by_status"][display_status] = target["by_status"].get(display_status, 0) + 1

            if len(bucket["instances"]) < _MAX_BUCKET_INSTANCES:
                inst = {
                    "instance_id": item["instance_id"],
                    "instance_number": item.get("instance_number"),
                    "role_id": role_id,
                    "group_id": gid,
                    "display_status": display_status,
                    "slot": item.get("slot"),
                    "cycles": item.get("cycles") or 0,
                    "step_id": cfg.get("step_id"),
                }
                task_ref = json.loads(item["task_ref"]) if item.get("task_ref") else None
                preview = _task_preview(node, task_ref, operator=operator, cache=task_cache)
                if preview:
                    inst["task_preview"] = preview
                if operator and display_status == "blocked" and item.get("driver_block"):
                    inst["blocked_reason"] = item["driver_block"]
                bucket["instances"].append(inst)
            else:
                bucket["instances_truncated"] = True

    roles_out = []
    totals = {
        "total_instances": 0,
        "standing_instances": 0,
        "triggered_instances": 0,
        "running_instances": 0,
        "active_instances": 0,
        "blocked_instances": 0,
    }
    for entry in roles.values():
        buckets = sorted(
            entry.pop("_buckets").values(),
            key=lambda b: (
                -b["count"],
                -b["running_count"],
                -(b["configured_capacity"] if isinstance(b["configured_capacity"], int) else -1),
                b["group_id"] or "",
                b["model"] or "",
            ),
        )
        entry["config_count"] = len(buckets)
        entry["configs"] = buckets
        roles_out.append(entry)
        totals["total_instances"] += entry["total"]
        totals["standing_instances"] += entry["standing_count"]
        totals["triggered_instances"] += entry["triggered_count"]
        totals["running_instances"] += entry["running_count"]
        totals["active_instances"] += entry["active_count"]
        totals["blocked_instances"] += entry["blocked_count"]

    return {
        "version": node.config.version,
        **totals,
        "role_count": len(roles_out),
        "roles": roles_out,
    }
