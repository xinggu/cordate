"""Ordered task messages in the native record store, scoped to one trigger occurrence."""

import json

from cordate.errors import ResearchError
from cordate.util import get_path
from .control_rows import control_changes, instance_claims

MATERIAL = "_cordate_task_discussion"
ACTION = "task_discussion"


def options(config, event):
    from .triggers import rule_enabled

    if not rule_enabled(config, event):
        return None
    configured = config.triggers[event["trigger_id"]].get("discussion")
    return {"wake": False} if configured is True else configured or None


def _identity(actor):
    return actor["node_id"], actor["id"]


def _member(control, event, principal):
    if principal.kind != "instance" or not principal.execution_id:
        return False
    if event.get("requester") and _identity(event["requester"]) == (principal.node_id, principal.instance_id):
        return event["requester"]["role_id"] == principal.role_id
    execution = control["executions"].get(principal.execution_id) or {}
    binding = execution.get("trigger") or {}
    if binding.get("event_id") != event["id"]:
        return False
    claim = control["claims"].get(execution.get("task_key")) or {}
    return (claim.get("instance_id") == principal.instance_id
            and claim.get("node_id") == principal.node_id and claim.get("trigger") == binding)


def _current(control, event):
    from .triggers import source_key

    ref = event["source"]
    key = source_key(event["trigger_id"], ref["material"], ref["id"])
    return control["trigger_sources"].get(key) == event["id"]


def _authorized(service, control, event_id, acl):
    event = control["trigger_events"].get(event_id)
    policy = options(service.config, event)
    if policy is None or not _member(control, event, acl.principal):
        raise ResearchError("discussion_not_visible", "该任务讨论对当前执行不可见")
    ref = event["source"]
    owner = acl.owner(ref["material"])
    record = service.store.get_record(ref["material"], ref["id"], owner)
    if not record or record.get("record_state") == "void":
        raise ResearchError("discussion_not_visible", "提交材料当前不可见")
    acl.read(ref["material"], record)
    return event, policy


def arguments(service, principal, args):
    control = service._control()
    execution = control["executions"].get(principal.execution_id) or {}
    local = service.store.get_local("executions", principal.execution_id) or {}
    event_id = args.get("event_id") or get_path(execution, "trigger.event_id") or get_path(local, "spec.discussion_wake.event_id")
    event, _ = _authorized(service, control, event_id, service._guard(principal))
    if "text" not in args:
        if args.keys() & {"notify", "wait", "reply_to"}:
            raise ResearchError("invalid_arguments", "点名、追问和答复须填写讨论正文")
        after = args.get("after", 0)
        rows = _rows(service.store, event["id"], after=after)
        posts = [row["domain"]["post"] for row in rows[:40]]
        return None, {
            "event_id":event["id"], "messages":posts,
            **({"next_after":posts[-1]["sequence"]} if len(rows) > 40 else {}),
        }
    if "after" in args:
        raise ResearchError("invalid_arguments", "发送讨论消息时无需提供阅读位置")
    return "state." + ACTION, {"event_id":event["id"], "material":event["source"]["material"],
                               **{key:args[key] for key in ("text", "notify", "wait", "reply_to") if key in args}}


def _recipient(control, event, target):
    requester = event.get("requester")
    if requester and target in ("requester", requester["id"]):
        return _identity(requester), requester["role_id"]
    claims = control["claims"]
    for key in instance_claims(claims, target):
        claim = claims[key]
        if (claim.get("trigger") or {}).get("event_id") == event["id"]:
            return (claim["node_id"], claim["instance_id"]), claim["role_id"]
    raise ResearchError("discussion_recipient", "该实例当前未承接本次任务")


def _seat(actor, event):
    from .triggers import slot_label

    binding = actor.get("trigger") or {}
    if binding.get("event_id") != event["id"]:
        return None
    return slot_label(actor["role_id"], binding["index"])


def _own_wait(event, actor):
    seat = _seat(actor, event)
    wait = event.get("discussion_waits", {}).get(seat)
    if (wait and (wait["node"], wait["instance"]) == (actor["node_id"], actor["instance_id"])
            and wait.get("attempt", 0) == actor["trigger"]["attempt"]):
        return wait
    return None


def require_answer(event, actor):
    waiting = _own_wait(event, actor)
    if waiting and not waiting.get("response"):
        raise ResearchError("discussion_reply_pending", "这份追问仍在等待被点名者的答复")


def _earlier_post(store, event, sequence):
    with store.lock:
        row = store.db.execute("""SELECT body FROM records
            WHERE material=? AND owner='shared' AND json_extract(body,'$.domain.event')=?
            AND json_extract(body,'$.domain.sequence')=?""", (MATERIAL, event, sequence)).fetchone()
    return json.loads(row[0]) if row else None


def _reply(service, control, event, args, author, recipient, record_id):
    number = args["reply_to"]
    if type(number) is not int or not 0 < number <= 9007199254740991:
        raise ResearchError("invalid_arguments", "答复对象须是本讨论中的消息序号")
    earlier = _earlier_post(service.store, event["id"], number)
    if not earlier:
        raise ResearchError("discussion_question_missing", "本讨论中没有对应的消息")
    domain = earlier["domain"]
    seat = domain.get("wait_seat")
    if seat is None:
        return recipient
    waiting = event.get("discussion_waits", {}).get(seat)
    original = control["executions"].get((waiting or {}).get("execution")) or {}
    claim = control["claims"].get(original.get("task_key")) or {}
    if not waiting or waiting["sequence"] != number or _own_wait(event, claim) is not waiting:
        raise ResearchError("discussion_question_expired", "这条追问对应的承办已结束或已被替换")
    if _identity(author) != (domain["notify_node"], domain["notify_instance"]):
        raise ResearchError("discussion_reply_not_addressed", "这条追问需要被点名者答复")
    if waiting.get("response"):
        raise ResearchError("discussion_already_answered", "这条追问已收到用于恢复任务的答复")
    asker = _identity(earlier["author"])
    if recipient and recipient != asker:
        raise ResearchError("discussion_recipient", "答复将发送给提出这条追问的参与者")
    waiting["response"] = record_id
    return asker


def evaluate(service, command, acl, itemized, *, execution):
    args = command["args"]
    control = service._control(itemized=itemized)
    if execution and execution.get("finished"):
        # Admission already matched this write to a pending operation on the closed execution.
        binding = execution.get("trigger") or {}
        bound_event = control["trigger_events"].get(binding.get("event_id"))
        acl.bind_read_snapshot({**execution, "finished": False}, bound_event)
    event, policy = _authorized(service, control, args["event_id"], acl)
    if command.get("owner") != "shared" or event["source"]["material"] != args["material"]:
        raise ResearchError("invalid_owner", "讨论消息的材料与投递范围不匹配")
    if not _current(control, event) or len(event["closed"]) >= sum(event["roles"].values()):
        raise ResearchError("discussion_closed", "本次交接已经结束")
    text = args["text"]
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ResearchError("invalid_arguments", "讨论正文须为 1 至 4000 字符")
    recipient = recipient_role = None
    if "notify" in args:
        if not policy.get("wake"):
            raise ResearchError("discussion_wake_disabled", "这条交接未启用点名唤醒")
        if not isinstance(args["notify"], str) or not args["notify"] or len(args["notify"]) > 256:
            raise ResearchError("invalid_arguments", "接收实例编号无效")
        recipient, recipient_role = _recipient(control, event, args["notify"])
        if recipient == (acl.principal.node_id, acl.principal.instance_id):
            raise ResearchError("discussion_recipient", "请选择另一位参与者")
    ask = args.get("wait", False)
    if type(ask) is not bool:
        raise ResearchError("invalid_arguments", "等待答复须提供布尔值")
    actor = acl.principal
    execution = control["executions"].get(actor.execution_id) or {}
    author = service._author(actor)
    seat = _seat(execution, event)
    if ask:
        if not seat or not recipient:
            raise ResearchError("discussion_wait_requires_receiver", "承办者须点名接收人后才能挂起等待答复")
        prior = _own_wait(event, execution)
        if prior and (not prior.get("response") or prior["execution"] == actor.execution_id):
            raise ResearchError("discussion_reply_pending", "本轮已有等待答复的追问")
        if seat in event.get("results", {}):
            raise ResearchError("discussion_closed", "本名额已提交正式结论")
    if "reply_to" in args:
        recipient = _reply(service, control, event, args, author, recipient, command["record_id"])
    sequence = event["discussion_size"] = event.get("discussion_size", 0) + 1
    post = {"sequence":sequence, "text":text, "author":author}
    domain = {"event":event["id"], "sequence":sequence, "post":post}
    if ask:
        event.setdefault("discussion_waits", {})[seat] = {
            "sequence":sequence, "node":actor.node_id, "instance":actor.instance_id,
            "execution":actor.execution_id, "attempt":execution["trigger"]["attempt"],
            "recipient_role":recipient_role,
        }
        domain["wait_seat"] = seat
        post["awaiting_reply"] = True
    if "reply_to" in args:
        post["reply_to"] = args["reply_to"]
    if recipient:
        node, instance = recipient
        domain["notify_node"], domain["notify_instance"] = node, instance
        post["notify"] = instance
    record = {"id":command["record_id"], "record_type":"item", "record_state":"active",
              "author":author, "domain":domain, "created_at":command["time"]}
    shared, removed = control_changes(control, itemized=itemized)
    return {"records":[(MATERIAL, "shared", record)], "shared":shared, "removed_keys":removed,
            "result":{"record_ids":[record["id"]], "event_id":event["id"], "sequence":sequence,
                      **({"awaiting_reply":True} if ask else {})}}


def _rows(store, event_id, *, after=0, recipient=None):
    filters = ""
    args = [event_id, after]
    if recipient:
        filters = """AND json_extract(records.body,'$.domain.notify_node')=?
                     AND json_extract(records.body,'$.domain.notify_instance')=?
                     AND NOT EXISTS (SELECT 1 FROM local WHERE namespace='message_deliveries' AND key=records.id)"""
        args.extend(recipient)
    with store.lock:
        rows = store.db.execute(f"""SELECT body FROM records WHERE material='{MATERIAL}' AND owner='shared'
                   AND json_extract(body,'$.domain.event')=? AND json_extract(body,'$.domain.sequence')>?
                   {filters} ORDER BY json_extract(body,'$.domain.sequence') LIMIT 41""", args).fetchall()
    return [json.loads(row[0]) for row in rows]


def _message(row):
    post = row["domain"]["post"]
    return {"id":row["id"], "content":post["text"], "event_id":row["domain"]["event"],
            "sender_type":"discussion", "sender_role":post["author"]["role_id"],
            "sender_instance":post["author"]["id"], "sequence":post["sequence"],
            **{key:post[key] for key in ("awaiting_reply", "reply_to") if key in post}}


def wait_request(runtime, execution):
    spec = execution["spec"]
    binding = spec.get("trigger")
    if not binding:
        return None
    event = runtime.state._control()["trigger_events"].get(binding["event_id"])
    if not event:
        return None
    wait = _own_wait(event, spec)
    if wait and wait["execution"] == execution["execution_id"]:
        return {"event_id":event["id"], "sequence":wait["sequence"],
                **({"recipient_role":wait["recipient_role"]} if wait.get("recipient_role") else {})}
    return None


def wait_response(runtime, instance, resolved, selected=None):
    waiting = instance.get("discussion_wait")
    if not waiting:
        return {}
    service = runtime.state
    control = service._control()
    event = control["trigger_events"].get(waiting["event_id"])
    if not options(service.config, event) or not _current(control, event):
        return {}
    claim = control["claims"].get(instance.get("task_key")) or {}
    reply = _own_wait(event, {**instance, "node_id":runtime.config.node_id})
    if (not reply or reply["sequence"] != waiting["sequence"] or not reply.get("response")
            or claim.get("node_id") != runtime.config.node_id or claim.get("instance_id") != instance["instance_id"]):
        return {}
    row = service.store.get_record(MATERIAL, reply["response"])
    if not row:
        return {}
    principal = runtime._principal(instance, resolved, selected=selected)
    try:
        acl = service._guard(principal)
        acl.bind_read_snapshot(claim, event)
        ref = event["source"]
        record = service.store.get_record(ref["material"], ref["id"], acl.owner(ref["material"]))
        if not record:
            return {}
        acl.read(ref["material"], record)
    except ResearchError as exc:
        if exc.code in {"not_found_or_not_visible", "permission_denied", "role_revoked"}:
            return {}
        raise
    message = _message(row)
    question = _earlier_post(service.store, event["id"], reply["sequence"])
    if question:
        message["question"] = question["domain"]["post"]["text"]
    return {row["id"]:message}


def pending(runtime, instance, resolved, selected=None):
    """An addressed message may run a waiting requester for one discussion turn."""
    events = dict.fromkeys((instance.get("feedback_wait") or {}).get("events", ()))
    if binding := instance.get("trigger"):
        events[binding["event_id"]] = None
    service = runtime.state
    if not any(rule.get("discussion") for rule in service.config.triggers.values()):
        return {}
    principal = runtime._principal(instance, resolved, selected=selected)
    control = service._control()
    result = {}
    for event_id in events:
        if not event_id:
            continue
        event = control["trigger_events"].get(event_id)
        if not (options(service.config, event) or {}).get("wake") or not _current(control, event):
            continue
        ref = event["source"]
        try:
            acl = service._guard(principal)
            record = service.store.get_record(ref["material"], ref["id"], acl.owner(ref["material"]))
            if not record or record.get("record_state") == "void":
                continue
            acl.read(ref["material"], record)
        except ResearchError as exc:
            if exc.code in {"not_found_or_not_visible", "permission_denied", "role_revoked"}:
                continue
            raise
        for row in _rows(service.store, event_id, recipient=(principal.node_id, principal.instance_id))[:12-len(result)]:
            result[row["id"]] = _message(row)
        if len(result) == 12:
            break
    return result
