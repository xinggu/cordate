"""Independent conclusions on the existing confirmed trigger occurrence."""

from cordate.util import digest
from cordate.config.loader import handoff_outcomes
from .control_rows import control_changes
from .permissions import fail
from .triggers import rule_enabled, slot_label, source_key, validate_slot
from .workflow import check_subject_pin


def validate_status(config, event, status):
    rule = config.triggers[event["trigger_id"]]
    if "result" in rule and status not in handoff_outcomes(config.states, rule):
        fail("task_result", "请选择此交接允许的正式结论")


def validate_bound_result(service, control, event, execution, args):
    """Direct write must resolve the exact occurrence, never another revision."""
    validate_status(service.config, event, args["status"])
    claim = control["claims"].get(execution["task_key"])
    if (not rule_enabled(service.config, event) or not claim
            or any(claim[k] != execution[k] for k in ("instance_id", "node_id", "role_id", "trigger"))):
        fail("task_not_bound", "当前执行没有承接这份任务")
    if event.get("resolution"):
        fail("task_result_conflict", "本次交接已提交正式结论")
    ref = event["source"]
    identity = source_key(event["trigger_id"], ref["material"], ref["id"])
    if (control["trigger_sources"].get(identity) != event["id"]
            or service.store.record_revision(ref["material"], ref["id"], "shared") != event["source_revision"]):
        fail("conflict", "任务绑定的材料版本已经变化，请重新送交")
    # A workflow ticket also pins the version of the record it is about.
    check_subject_pin(service, ref, execution)


def record_result(service, command, acl, execution, *, itemized):
    current = service._control(itemized=itemized)
    event = validate_slot(service, current, execution)
    if event is None or event["trigger_id"] not in service.config.task_result_rules:
        fail("task_not_bound", "当前执行未绑定可以独立提交结论的任务")
    claim = current["claims"].get(execution["task_key"])
    if not claim or any(claim[k] != execution[k] for k in ("instance_id", "node_id", "role_id", "trigger")):
        fail("task_not_bound", "当前执行没有承接这份任务")

    args = command["args"]
    if "output" in args:
        fail("invalid_arguments", "多人独立结论不支持结构化输出")
    validate_status(service.config, event, args["status"])
    references = args.get("evidence_refs", [])
    if ("reason" in args and not isinstance(args["reason"], str)
            or not isinstance(references, list)
            or any(not isinstance(ref, dict) or set(ref) != {"material", "id"}
                   or not all(isinstance(v, str) for v in ref.values()) for ref in references)):
        fail("invalid_arguments", "正式结论的理由或证据引用格式有误")
    material = args["material"]
    ref = event["source"]
    revision = event["source_revision"]
    identity = source_key(event["trigger_id"], ref["material"], ref["id"])
    if (ref != {"material": material, "id": args["id"]}
            or args.get("expected_revision") != revision
            or current["trigger_sources"].get(identity) != event["id"]):
        fail("conflict", "任务绑定的材料版本已经变化，请重新送审")
    if command.get("owner") != "shared" or acl.owner(material) != "shared":
        fail("invalid_owner", "独立结论须绑定共享材料")
    record = service.store.get_record(material, ref["id"], "shared")
    if (not record or record["_revision"] != revision
            or record["record_state"] != event["source_state"]
            or record["record_state"] not in ("active", "proposal")):
        fail("conflict", "任务绑定的材料版本已经变化，请重新送审")
    acl.read(material, record)
    schema = acl.definition(material)
    proposal = schema.get("proposal")
    if proposal and record["record_state"] == "proposal":
        if (record["status"] != proposal["pending"]
                or args["status"] not in [schema.get("initial_status"), *proposal.get("returned", [])]):
            fail("invalid_transition", "该提案状态不能提交此结论")
    elif proposal and args["status"] in [proposal["pending"], *proposal.get("returned", [])]:
        fail("invalid_transition", "正式记录不能转回提案状态")
    service._status(schema, record, args, acl, material)
    for evidence in references:
        service._reference(evidence, acl, "shared")

    role = execution["role_id"]
    slot = slot_label(role, execution["trigger"]["index"])
    conclusion = {k: args[k] for k in ("status", "reason", "evidence_refs") if k in args}
    signature = digest(conclusion)
    votes = event.setdefault("results", {})
    prior = votes.get(slot)
    if prior is not None and prior["signature"] != signature:
        fail("task_result_conflict", "本席已提交正式结论")
    if prior is None:
        votes[slot] = {**conclusion, "role": role, "order": len(votes) + 1,
                       "signature": signature}
    shared, removed = control_changes(current, itemized)
    return {"records": [], "shared": shared, "removed_keys": removed, "result": {
        "material": material, "record_ids": [], "event_id": event["id"],
        "slot": slot, "status": args["status"],
    }}
