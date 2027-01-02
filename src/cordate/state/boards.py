"""Thread authority and stable-ID post changes within the normal ordered material commit."""

from copy import deepcopy

from ..errors import ResearchError
from ..util import digest


def deny(message):
    raise ResearchError("permission_denied", message)


def permits(acl, material, action):
    try:
        acl.specs("write", material, action)
    except ResearchError:
        return False
    return True


def capabilities(acl, material):
    result = {
        "start_topic": permits(acl, material, "start_topic"),
        "reply_scope": (
            "all"
            if permits(acl, material, "reply")
            else "assigned"
            if permits(acl, material, "reply_assigned")
            else None
        ),
        "edit_own": permits(acl, material, "edit_own"),
        "manage_topics": permits(acl, material, "manage_topics"),
    }
    if result["reply_scope"] == "assigned":
        result["assigned_topic"] = bound_topic(acl.service, acl, material)
    return result


def canonical(service, acl, material, ref, *, posting=False, visible_links=False):
    """Resolve old reply-only chains and external discussion subjects without trusting the caller's root."""
    seen = set()
    owner = acl.owner(material)
    while True:
        post = service._reference(ref, acl, owner, read=False)
        if not acl.reference_visible(ref, target=post):
            raise ResearchError("invalid_reference", "引用的主题或帖子不可见")
        if posting and not seen and post.get("board_removed"):
            raise ResearchError("invalid_reference", "不能向已撤回或隐藏的帖子发起回复")
        if ref["material"] != material:
            return ref
        if ref["id"] in seen:
            raise ResearchError("invalid_reference", "主题引用形成了循环")
        seen.add(ref["id"])
        link = "thread_ref" if post.get("thread_ref") else "reply_to"
        parent = post.get(link)
        if visible_links and parent and acl.read(material, post).get(link) != parent:
            raise ResearchError("invalid_reference", "引用的主题关联不可见")
        if not parent:
            return ref
        ref = parent


def entry_topic(service, acl, material, entry):
    refs = [
        canonical(service, acl, material, entry[k], posting=True)
        for k in ("thread_ref", "reply_to")
        if k in entry
    ]
    if len(refs) == 2 and refs[0] != refs[1]:
        raise ResearchError("invalid_reference", "被回复的帖子属于另一个主题")
    return refs[0] if refs else None


def validate_thread_references(service, acl, material, post, root):
    fields = acl.definition(material)["domain_fields"]
    for key, value in post.get("domain", {}).items():
        if not fields[key].get("same_topic"):
            continue
        refs = value if isinstance(value, list) else [value]
        for ref in refs:
            if ref["material"] != material or canonical(service, acl, material, ref, visible_links=True) != root:
                raise ResearchError("invalid_reference", "所引用的帖子必须属于当前主题")


def topic_id(material, ref):
    return ref["id"] if ref["material"] == material else "board_anchor_" + digest(ref)


def task_board(schema, states):
    field = schema.get("domain_fields", {}).get("topic", {})
    target = field.get("reference_where", {}).get("material")
    if field.get("type") == "record_ref" and states.get(target, {}).get("kind") == "message_board":
        return target
    return None


def bound_topic(service, acl, material):
    actor = acl.principal
    ex = service._control()["executions"].get(actor.execution_id) if actor.execution_id else None
    if (
        actor.kind != "instance"
        or not ex
        or ex.get("finished")
        or ex.get("fenced")
        or any(ex.get(k) != getattr(actor, k) for k in ("node_id", "instance_id", "role_id"))
    ):
        return None
    task = ex.get("task_ref")
    if not task:
        return None
    try:
        if task["material"] == material:
            return canonical(service, acl, material, task)
        row = service._reference(task, acl, acl.owner(material))
        visible = acl.read(task["material"], row)
        fields = acl.definition(task["material"])["domain_fields"]
        domain = visible.get("domain", {})
        # Task-system records carry their contract inputs under domain.input.
        # If the task type declares a record reference to this board, that
        # input is the execution's single assigned topic.
        task_spec = getattr(service.config, "tasks", None)
        if (
            isinstance(task_spec, dict)
            and task_spec.get("material") == task["material"]
        ):
            type_def = (task_spec.get("types") or {}).get(domain.get("kind"))
            contract = type_def.get("input") if isinstance(type_def, dict) else None
            supplied = domain.get("input")
            if isinstance(contract, dict) and isinstance(supplied, dict):
                candidates = []
                for name, field in contract.items():
                    where = field.get("reference_where") if isinstance(field, dict) else None
                    ref = supplied.get(name)
                    if (
                        isinstance(field, dict)
                        and field.get("type") == "record_ref"
                        and isinstance(where, dict)
                        and where.get("material") == material
                        and isinstance(ref, dict)
                        and ref.get("material") == material
                        and isinstance(ref.get("id"), str)
                    ):
                        candidates.append((name, ref))
                chosen = next(
                    (ref for name, ref in candidates if name == "topic"),
                    candidates[0][1] if len(candidates) == 1 else None,
                )
                if chosen is not None:
                    return canonical(service, acl, material, chosen)
        if row.get("_board_assignment") or "topic" in row.get("domain", {}):
            ref = domain.get("topic")
            if (
                fields.get("topic", {}).get("type") == "record_ref"
                and ref
                and ref["material"] == material
            ):
                return canonical(service, acl, material, ref)
            return None
        # Older team assignments carried the one opening post in their typed input list.
        if fields.get("inputs", {}).get("items") == "record_ref":
            roots = [
                r
                for r in domain.get("inputs", [])
                if r["material"] == material and canonical(service, acl, material, r) == r
            ]
            if roots and all(r == roots[0] for r in roots):
                return roots[0]
    except ResearchError:
        return None
    return None


def existing_subject(service, acl, material, ref):
    # A reference to an unrelated external task must not turn a reply-only grant
    # into permission to introduce a new discussion on this board.
    for row in service.store.db.execute(
        """SELECT id FROM records WHERE material=? AND owner=?
            AND json_extract(body,'$.record_state')='active' AND
            ((json_extract(body,'$.thread_ref.material')=? AND json_extract(body,'$.thread_ref.id')=?) OR
             (json_extract(body,'$.reply_to.material')=? AND json_extract(body,'$.reply_to.id')=?))""",
        (material, acl.owner(material), ref["material"], ref["id"], ref["material"], ref["id"]),
    ):
        if acl.reference_visible({"material": material, "id": row[0]}):
            return True
    return False


def allow_post(service, acl, material, entry, *, append):
    ref = entry_topic(service, acl, material, entry)
    if ref:
        root = service.store.get_record(material, topic_id(material, ref), acl.owner(material))
        if root and (root.get("topic_status", "open") != "open" or root.get("board_removed")):
            deny("该主题已关闭、归档或撤回")
    if not append:
        return ref
    if ref is None or (
        ref["material"] != material
        and not (permits(acl, material, "start_topic") and permits(acl, material, "reply"))
        and not existing_subject(service, acl, material, ref)
    ):
        action = "start_topic"
    elif permits(acl, material, "reply"):
        action = "reply"
    else:
        action = "reply_assigned"
        acl.specs("write", material, action)
        if bound_topic(service, acl, material) != ref:
            deny("只能回复当前任务指定的主题")
    specs = acl.write(material, action, payload=entry)
    if any(spec.get("records") == "bound_record" for spec in specs):
        deny("当前绑定记录的权限不能用于创建新帖")
    return ref


def owns(acl, post):
    author = post.get("author", {})
    return (
        acl.own(post)
        and author.get("node_id") == acl.principal.node_id
        and (acl.principal.kind != "instance" or bool(acl.principal.instance_id))
    )


def version_id(rid, version):
    return "board_version_" + digest([rid, version])


EPOCH_ID = "board_moderation_epoch"


def epoch(service, material, owner):
    if service.config.states[material]["kind"] == "message_board":
        rec = service.store.get_record(material, EPOCH_ID, owner)
        if rec:
            return {"board_epoch": rec["_event"]}
    return {}


def previous(service, acl, material, current, number):
    acl.read(material, current)
    try:
        acl.write(material, "manage_topics", current)
    except ResearchError:
        if not owns(acl, current) or current.get("board_removed") == "hidden":
            deny("只有获准的原作者或管理者能查看历史版本")
        acl.write(material, "edit_own", current)
    if number == current.get("board_version", 1):
        return current
    archived = service.store.get_record(material, version_id(current["id"], number), acl.owner(material))
    if not archived or archived.get("record_type") != "board_internal":
        raise ResearchError("not_found_or_not_visible", "没有这个帖子版本")
    return archived["_post"]


def change(service, acl, material, old, args, command):
    """Return records to commit. Archived versions are inaccessible through ordinary material reads."""
    op = args["operation"]
    acl.read(material, old)
    owner = acl.owner(material)
    ref = canonical(service, acl, material, {"material": material, "id": old["id"]})
    root_id = topic_id(material, ref)
    root = service.store.get_record(material, root_id, owner)
    own_op = op in ("edit", "withdraw")
    action = "edit_own" if own_op else "manage_topics"
    acl.write(material, action, old)
    if own_op and not owns(acl, old):
        deny("只能更正或撤回自己在本节点发表的帖子")
    if old.get("board_removed") and op not in ("reopen", "archive", "close"):
        deny("已撤回或隐藏的帖子不能再次修改")
    if op in ("edit", "withdraw", "hide"):
        post = old
        if op == "edit" and root and root.get("topic_status", "open") != "open":
            deny("主题关闭后不能编辑帖子")
    else:
        if ref["material"] == material and old["id"] != root_id:
            raise ResearchError("invalid_record", "请对主题首帖执行管理操作")
        post = root
        if not post:
            # Old boards sometimes use a task or fact as their subject. Keep its policy on this board.
            post = service._base(command, "message", acl.definition(material))
            post.update(id=root_id, domain={}, thread_ref=ref, board_anchor=True)
        acl.write(material, action, post if root else old)
    version = post.get("board_version", 1)
    if "expected_version" in args and args["expected_version"] != version:
        raise ResearchError("conflict", "帖子版本已改变，请重新读取")
    updated = deepcopy(post)
    payload = {}
    if op == "edit":
        if post.get("board_anchor"):
            deny("请使用管理操作修改主题标题")
        patch = args["domain"]
        payload["domain"] = patch
        fields = acl.definition(material)["domain_fields"]
        for key, value in patch.items():
            if value is None and key in fields and not fields[key].get("required"):
                updated["domain"].pop(key, None)
            else:
                updated["domain"][key] = deepcopy(value)
        service._domain(acl.definition(material), updated["domain"], acl, owner)
        validate_thread_references(service, acl, material, updated, ref)
    elif op in ("withdraw", "hide"):
        keys = ("domain", "content_ref", "topic_title", "category", "status_note")
        payload = {k: post[k] for k in keys if k in post}
        for k in keys:
            updated.pop(k, None)
        updated.update(domain={}, board_removed="withdrawn" if own_op else "hidden")
    elif op == "rename":
        updated["topic_title"] = payload["topic_title"] = args["title"].strip()
    else:
        status = {"close": "closed", "reopen": "open", "archive": "archived"}[op]
        if post.get("topic_status", "open") == status:
            raise ResearchError("invalid_transition", "主题已经处于该状态")
        if status == "open" and post.get("board_removed"):
            deny("已撤回或隐藏的主题不能重新开放")
        updated["topic_status"] = payload["topic_status"] = status
    acl.write(material, action, post, payload)
    updated["board_version"] = version + 1
    updated["board_event"] = {
        "action": op,
        "author": service._author(acl.principal),
        "time": command["time"],
    }
    if args.get("reason"):
        updated["board_event"]["reason"] = args["reason"]
    stored = {k: v for k, v in post.items() if k != "_revision"}
    archive = {
        "id": version_id(post["id"], version),
        "record_type": "board_internal",
        "record_state": "void",
        "_post": stored,
    }
    if post.get("content_ref"):
        archive["content_ref"] = post["content_ref"]
    records = [(material, owner, archive), (material, owner, updated)]
    if op in ("withdraw", "hide") or not epoch(service, material, owner):
        records.append(
            (
                material,
                owner,
                {
                    "id": EPOCH_ID,
                    "record_type": "board_internal",
                    "record_state": "void",
                    "_event": command["operation_id"],
                },
            )
        )
    return records, updated
