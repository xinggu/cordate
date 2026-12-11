"""Address local agent messages through the existing next-round delivery path."""

from cordate.errors import ResearchError
from cordate.models import Principal

MATERIAL = "user_messages"
ROUTING = ("domain.target_instance_id", "domain.target_node_id", "domain.delivery_mode", "domain.content")


def is_local_mailbox(schema):
    return schema.get("scope") == "node_private" and schema.get("kind") == "list"


def send_available(config, layers):
    from .permissions import path_allowed

    schema = config.states.get(MATERIAL, {})
    fields = schema.get("domain_fields", {})
    writable = [layer.get("write", {}).get(MATERIAL, {}) for layer in layers or ()]
    paths = (*ROUTING, "domain.delivery_state") if "delivery_state" in fields else ROUTING
    supplied = {path.removeprefix("domain.") for path in paths}
    fixed = {"delivery_mode": "next_round", "delivery_state": "saved"}
    return (is_local_mailbox(schema) and not schema.get("proposal")
            and all(fields.get(name, {}).get("type") == "string" for name in supplied)
            and all(name in supplied or not field.get("required") for name, field in fields.items())
            and all("enum" not in fields.get(name, {}) or value in fields[name]["enum"]
                    for name, value in fixed.items())
            and bool(writable)
            and all("append" in grant.get("actions", ()) and all(path_allowed(path, grant.get("fields")) for path in paths)
                    for grant in writable))


def send_args(config, principal, args):
    domain = {
        "target_node_id": principal.node_id,
        "target_instance_id": args["instance_id"],
        "content": args["content"],
        "delivery_mode": "next_round",
    }
    if "delivery_state" in config.states[MATERIAL]["domain_fields"]:
        domain["delivery_state"] = "saved"
    return {"material": MATERIAL, "entry": {"domain": domain}}


def visible_to(principal, record):
    author, domain = record.get("author", {}), record.get("domain", {})
    sent = author.get("node_id") == principal.node_id and author.get("id") == principal.instance_id
    addressed = domain.get("target_node_id") == principal.node_id and domain.get("target_instance_id") == principal.instance_id
    return principal.kind == "instance" and (sent or addressed)


def _recipient(service, sender, instance):
    from .permissions import Permissions

    target = instance.get("instance_id")
    role = instance.get("role_id")
    group = service.config.groups.get(instance.get("group_id"), {})
    if (not role or role not in service.config.characters or group.get("character") != role
            or instance.get("status") == "closed"):
        raise ResearchError("message_target", "接收实例不存在或无法接收本机私信")
    layers = [scope["permissions"] for scope in (group, instance) if "permissions" in scope]
    recipient = Principal(sender.project_id, sender.node_id, role, target, permission_layers=tuple(layers))
    try:
        acl = Permissions(service, recipient)
        acl.check_query_paths(MATERIAL, ROUTING)
        if any(grant.get("records", "all") != "all" for grant in acl.specs("read", MATERIAL)):
            raise ResearchError("permission_denied", "接收者需要读取送达给自己的消息")
    except ResearchError as exc:
        raise ResearchError("message_target", "接收实例不存在或无法接收本机私信") from exc
    return recipient


def check_delivery(service, sender, action, payload):
    if action != "append" or sender.kind != "instance":
        raise ResearchError("invalid_message", "本机私信使用追加方式提交")
    domain = payload.get("domain", {}) if isinstance(payload, dict) else {}
    if not isinstance(domain, dict):
        raise ResearchError("invalid_message", "消息正文和接收身份必须明确")
    body, target = domain.get("content"), domain.get("target_instance_id")
    if (domain.get("target_node_id") != sender.node_id or sender.node_id != service.config.node_id
            or domain.get("delivery_mode") != "next_round"
            or domain.get("delivery_state", "saved") != "saved"
            or not isinstance(body, str) or not body.strip() or len(body) > 64000
            or not isinstance(target, str) or not target or len(target) > 256):
        raise ResearchError("invalid_message", "本机私信需要有效正文和本节点的下一轮投递地址")
    _recipient(service, sender, service.store.get_local("instances", target) or {})


def peers(service, sender):
    """List reachable recipients working on the same confirmed input revision."""
    from .triggers import rule_enabled

    with service.store.lock:
        control = service._control()
        current = control["executions"].get(sender.execution_id) or {}
        events = control["trigger_events"]
        event = events.get((current.get("trigger") or {}).get("event_id"))
        if sender.node_id != service.config.node_id or not rule_enabled(service.config, event):
            return {"peers": []}
        ref = event["source"]
        acl = service._guard(sender)
        record = service.store.get_record(ref["material"], ref["id"], acl.owner(ref["material"]))
        acl.read(ref["material"], record)

        result = []
        for instance in service.store.scheduling_instances():
            if instance["instance_id"] == sender.instance_id or instance.get("task_ref") != ref:
                continue
            claim = control["claims"].get(instance.get("task_key")) or {}
            other = events.get((claim.get("trigger") or {}).get("event_id"))
            if (claim.get("instance_id") != instance["instance_id"] or claim.get("node_id") != sender.node_id
                    or not rule_enabled(service.config, other) or other["source"] != ref
                    or other["source_revision"] != event["source_revision"]):
                continue
            try:
                recipient = _recipient(service, sender, instance)
            except ResearchError:
                continue
            result.append({"instance_id": recipient.instance_id, "role": recipient.role_id})
        return {"peers": sorted(result, key=lambda peer: (peer["role"], peer["instance_id"]))}
