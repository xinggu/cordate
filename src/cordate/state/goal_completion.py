"""Link a goal's terminal transition to the template's authenticated, durable acceptance."""

from copy import deepcopy

from cordate.errors import ResearchError
from cordate.util import get_path

from .permissions import matches


def result_writer_matches(record, rule, writers):
    if not writers:
        return True
    status_writer = record.get("_status_writer") or {}
    writer = record.get("_result_writer") or status_writer
    if "status" in rule.get("where", {}) and status_writer.get("role_id") not in writers:
        return False
    return writer.get("role_id") in writers


def _qualifies(acl, material, record, rule, writers):
    if not result_writer_matches(record, rule, writers) or not matches(
        record, rule["where"]
    ):
        return False
    visible = acl.read(material, record)
    return (
        visible.get("id") == record["id"]
        and all(
            get_path(visible, path, _ABSENT) is not _ABSENT for path in rule["where"]
        )
        and matches(visible, rule["where"])
    )


_ABSENT = object()


def evidence(service, acl, policy, material, row):
    """Return the acceptance citation(s), checking only records visible to this writer."""
    receipt = policy.get("receipt")
    last = receipt or policy
    if material != last["material"] or not _qualifies(
        acl, material, row, last, policy["writer_roles"]
    ):
        return []
    here = {"material": material, "id": row["id"]}
    if row.get("status") and acl.definition(material).get(
        "status_requirements", {}
    ).get(row["status"]):
        service._status_evidence(
            acl.definition(material),
            row["status"],
            acl.read(material, row).get("status_note", {}),
            acl,
            material,
            row["id"],record=row,
        )
    if not receipt:
        # Recheck typed business references (e.g. a delivery's approved review) at acceptance.
        service._domain(acl.definition(material), row.get("domain", {}), acl, "shared")
        return [here]
    visible = acl.read(material, row)
    ref = get_path(visible, receipt["result_ref"])
    if not isinstance(ref, dict) or ref.get("material") != policy["material"]:
        return []
    result = service._reference(ref, acl, "shared")
    if not _qualifies(acl, ref["material"], result, policy, policy["writer_roles"]):
        return []
    if ref not in visible.get("status_note", {}).get("evidence_refs", []):
        raise ResearchError(
            "goal_evidence_required", "结案回执必须引用此项目已保存的验收结果"
        )
    return [ref, here]


def require_evidence(service, acl, policy, refs):
    last = policy.get("receipt", policy)
    for ref in refs:
        if isinstance(ref, dict) and ref.get("material") == last["material"]:
            row = service._reference(ref, acl, "shared")
            required = evidence(service, acl, policy, ref["material"], row)
            if required and all(item in refs for item in required):
                return
    raise ResearchError(
        "goal_evidence_required",
        "请先保存符合本方案原结项条件的验收结果，并引用其记录。",
    )


def close_with_result(service, acl, policy, material, records, command):
    """The qualifying final handoff and terminal goal share one ordered transaction."""
    if material != policy.get("receipt", policy)["material"]:
        return
    goal = policy["goal"]
    schema = service.config.states[goal]
    for _, _, row in records:
        if row.get("record_state") != "active":
            continue
        refs = evidence(service, acl, policy, material, row)
        if not refs:
            continue
        current = service.store.get_record(goal, "project_goal")
        if not current:
            raise ResearchError("goal_not_ready", "项目目标尚未初始化")
        note = {
            "status": "complete",
            "reason": "已保存并确认项目验收结果",
            "evidence_refs": refs,
        }
        acl.read(goal, current)
        service._status(schema, current, note, acl, goal)
        closed = deepcopy(current)
        closed.update(
            status="complete",
            _status_writer=service._writer(command),
            status_note={
                "reason": note["reason"],
                "evidence_refs": refs,
                "author": service._author(acl.principal),
            },
        )
        records.append((goal, "shared", closed))
        return
