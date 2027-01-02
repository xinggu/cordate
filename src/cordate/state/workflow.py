"""Workflow tickets, handoff cards and watchers on top of native state records.

The configuration layer compiles an authored ``workflow`` into a ticket
material, same-named dispatch triggers, role grants and a project completion
rule.  This module holds the state-layer semantics those compiled pieces rely
on: the framework-owned ticket fields, outcome routing, watcher opening and the
version pin that keeps an old conclusion off a newer draft.

Everything here is deterministic.  ``StateService.evaluate`` is a pure function
of one command and the confirmed head, rerun by every voter, so ticket
identities derive from the command and never from time or randomness.
"""

from __future__ import annotations

import copy

from cordate.errors import ResearchError
from cordate.util import digest

from .triggers import matching

RESERVED_STATUSES = ("pending", "cancelled")
ACTIVE = "active"
TICKET_ID_LENGTH = 24
_MISSING = object()
FRAMEWORK_FIELDS = (
    "kind",
    "subject",
    "subject_revision",
    "dispatch_mode",
    "max_claims",
    "parent",
    "input",
    "output",
    "pins",
)


def fail(code, message):
    raise ResearchError(code, message)


def spec(config):
    """Return the normalized workflow metadata, or None when unconfigured."""
    value = (getattr(config, "raw", None) or {}).get("workflow")
    if not isinstance(value, dict) or not isinstance(value.get("material"), str):
        return None
    if not isinstance(value.get("tasks"), dict) or not value["tasks"]:
        return None
    return value


def ticket_material(config):
    value = spec(config)
    return value["material"] if value else None


def task_definition(config, kind):
    value = spec(config)
    definition = value["tasks"].get(kind) if value and isinstance(kind, str) else None
    return definition if isinstance(definition, dict) else None


def route_target(value):
    """Return the destination of one normalized ``on_result`` entry, or None."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        target = value.get("task")
        return target if isinstance(target, str) and target else None
    return None


def route_map(value):
    """Return a fresh copy of one ``on_result`` route's field map."""
    if isinstance(value, dict) and isinstance(value.get("map"), dict):
        return dict(value["map"])
    return {}


def _output_field_summary(name, definition):
    if not isinstance(name, str) or not name or not isinstance(definition, dict):
        return None
    field = {
        "name": name,
        "type": definition.get("type") if isinstance(definition.get("type"), str) else "object",
        "required": bool(definition.get("required")),
        "description": (
            definition.get("description")
            if isinstance(definition.get("description"), str)
            else ""
        ),
    }
    if field["type"] == "array" and isinstance(definition.get("items"), str):
        field["items"] = definition["items"]
    if isinstance(definition.get("enum"), list):
        field["enum"] = copy.deepcopy(definition["enum"])
    return field


def contract_summary(config, kind):
    """Return sanitized, model-facing delivery guidance for one task type.

    This intentionally excludes dispatch, routing, eligibility and assignment
    metadata.  It carries only the configured title/description, the output
    contract fields and the operator-authored user guide.
    """
    definition = task_definition(config, kind)
    if not isinstance(definition, dict):
        return None
    summary = {}
    if isinstance(definition.get("title"), str) and definition["title"].strip():
        summary["title"] = definition["title"]
    if (
        isinstance(definition.get("description"), str)
        and definition["description"].strip()
    ):
        summary["description"] = definition["description"]
    if isinstance(definition.get("guide"), str) and definition["guide"].strip():
        summary["guide"] = definition["guide"]
    output = definition.get("output")
    if isinstance(output, dict):
        fields = [
            field
            for name, definition_field in output.items()
            if (field := _output_field_summary(name, definition_field)) is not None
        ]
        if fields:
            summary["output"] = fields
    return summary or None


def subject_ref(record):
    """The record a ticket is about, when it declares one."""
    domain = (record or {}).get("domain")
    subject = domain.get("subject") if isinstance(domain, dict) else None
    if (
        isinstance(subject, dict)
        and isinstance(subject.get("material"), str)
        and isinstance(subject.get("id"), str)
    ):
        return {"material": subject["material"], "id": subject["id"]}
    return None


def subject_input_field(definition):
    """Return the input field that declares itself as the task's primary subject."""
    fields = definition.get("input") if isinstance(definition, dict) else None
    if not isinstance(fields, dict):
        return None
    for name, field in fields.items():
        if isinstance(field, dict) and field.get("subject") is True:
            return name
    return None


def _ref_revision(service, ref, acl, owner):
    target = service._reference(ref, acl, owner)
    revision = target.get("_revision")
    pending = getattr(acl, "_pending_records", {}) if acl is not None else {}
    if (ref["material"], ref["id"]) in pending:
        stored = service.store.get_record(
            ref["material"], ref["id"], acl.owner(ref["material"])
        )
        revision = (stored.get("_revision", 0) if stored else 0) + 1
    elif revision is None:
        revision = 1
    return revision


def _valid_ref(value):
    if not isinstance(value, dict):
        return None
    material, record_id = value.get("material"), value.get("id")
    if not isinstance(material, str) or not material:
        return None
    if not isinstance(record_id, str) or not record_id:
        return None
    return {"material": material, "id": record_id}


def prepare_subject_input(service, material, domain):
    """Populate a subject-designated input field from an inherited subject.

    Watchers and automatic handoffs already carry a framework ``domain.subject``.
    When a task type declares its primary target inside ``input`` instead of the
    legacy top-level ``subject``, copy that inherited reference into the input
    field before input-contract validation runs.
    """
    if ticket_material(service.config) != material or not isinstance(domain, dict):
        return domain
    definition = task_definition(service.config, domain.get("kind"))
    field = subject_input_field(definition)
    if field is None:
        return domain
    subject = _valid_ref(domain.get("subject"))
    if subject is None:
        return domain
    values = domain.get("input", _MISSING)
    if values is _MISSING:
        updated = copy.deepcopy(domain)
        updated["input"] = {field: copy.deepcopy(subject)}
        return updated
    if not isinstance(values, dict) or field in values:
        return domain
    updated = copy.deepcopy(domain)
    updated["input"][field] = copy.deepcopy(subject)
    return updated


def finalize_subject_input(service, material, domain, acl, owner):
    """Derive framework ``subject`` and ``subject_revision`` from an input field."""
    if ticket_material(service.config) != material or not isinstance(domain, dict):
        return domain
    definition = task_definition(service.config, domain.get("kind"))
    field = subject_input_field(definition)
    if field is None:
        return domain
    updated = copy.deepcopy(domain)
    values = updated.get("input")
    ref = _valid_ref(values.get(field)) if isinstance(values, dict) else None
    if ref is None:
        updated.pop("subject", None)
        updated.pop("subject_revision", None)
        return updated
    updated["subject"] = ref
    updated["subject_revision"] = _ref_revision(service, ref, acl, owner)
    return updated


def written_by(record, execution):
    """Whether the bound execution itself wrote the current version.

    An in-place update keeps the original ``_status_writer`` and only moves
    ``updated_by``, so the most recent writer wins when both are present.
    """
    instance_id = (execution or {}).get("instance_id")
    if not instance_id or not isinstance(record, dict):
        return False
    writer = record.get("updated_by")
    if not isinstance(writer, dict):
        writer = record.get("_status_writer")
    if not isinstance(writer, dict):
        return False
    return writer.get("instance_id") == instance_id or writer.get("id") == instance_id


def dispatch_fields(definition):
    """The dispatch metadata the framework owns for one ticket type."""
    fields = {
        "dispatch_mode": "passive_claim"
        if definition.get("claim") == "passive"
        else "active_trigger"
    }
    if definition.get("max_claims") is not None:
        fields["max_claims"] = definition["max_claims"]
    return fields


def validate_entry(service, material, entry, acl, owner):
    """Validate a ticket's input contract and return framework-owned pins.

    Called by ``StateService._entry`` after the generic domain validation.
    Creation never accepts a non-empty output: conclusions carrying output are
    written only by the bound execution during a status transition.
    """
    if ticket_material(service.config) != material:
        return None
    domain = entry.get("domain") if isinstance(entry, dict) else None
    if not isinstance(domain, dict):
        return None
    definition = task_definition(service.config, domain.get("kind"))
    if definition is None:
        fail("invalid_record", "工单类型未在 workflow 中声明")
    if "output" in domain:
        output = domain.get("output")
        if output:
            fail("invalid_record", "创建工单时不能提交输出，输出只能通过 task.reply 提交")
    contract = definition.get("input")
    supplied = domain.get("input", _MISSING)
    if not isinstance(contract, dict):
        if supplied is not _MISSING and supplied:
            fail("invalid_record", "此工单类型未声明输入字段")
        return None
    if supplied is _MISSING:
        supplied = {}
    if not isinstance(supplied, dict):
        fail("invalid_record", "工单输入必须是对象")
    unknown = sorted(set(supplied) - set(contract))
    if unknown:
        fail("invalid_record", "工单输入包含未声明字段: " + ", ".join(unknown))
    for name, field in contract.items():
        if name not in supplied:
            if isinstance(field, dict) and field.get("required"):
                fail("invalid_record", "工单输入缺少必填字段: " + name)
            continue
        service._value(supplied[name], field, acl, owner)
    pins = {}
    for name, field in contract.items():
        if (
            name not in supplied
            or not isinstance(field, dict)
            or field.get("pin") is not True
            or field.get("type") != "record_ref"
        ):
            continue
        ref = supplied[name]
        pins[name] = {
            "material": ref["material"],
            "id": ref["id"],
            "revision": _ref_revision(service, ref, acl, owner),
        }
    return pins or None


def validate_output(service, material, record, output, acl, owner, *, supplied):
    """Validate a ticket conclusion's structured output against its contract."""
    if ticket_material(service.config) != material:
        return None
    definition = task_definition(service.config, (record.get("domain") or {}).get("kind"))
    if definition is None:
        fail("invalid_record", "工单类型未在 workflow 中声明")
    contract = definition.get("output")
    if not supplied:
        if isinstance(contract, dict):
            missing = sorted(
                name
                for name, field in contract.items()
                if isinstance(field, dict) and field.get("required")
            )
            if missing:
                fail("invalid_record", "工单结论缺少必填输出字段: " + ", ".join(missing))
        return None
    if not isinstance(output, dict):
        fail("invalid_record", "工单输出必须是对象")
    if not isinstance(contract, dict):
        if output:
            fail("invalid_record", "此工单类型未声明输出字段")
        return None
    unknown = sorted(set(output) - set(contract))
    if unknown:
        fail("invalid_record", "工单输出包含未声明字段: " + ", ".join(unknown))
    missing = sorted(
        name
        for name, field in contract.items()
        if isinstance(field, dict) and field.get("required") and name not in output
    )
    if missing:
        fail("invalid_record", "工单结论缺少必填输出字段: " + ", ".join(missing))
    for name, field in contract.items():
        if name in output:
            service._value(output[name], field, acl, owner)
    return copy.deepcopy(output)


def ticket_entry(service, material, payload):
    """Return a copy of a submitted entry with the framework-owned fields.

    The caller's arguments are never mutated: evaluation reruns on every voter
    and the registered command must keep its original request.
    """
    if ticket_material(service.config) != material or not isinstance(payload, dict):
        return payload
    if not isinstance(payload.get("domain", {}), dict):
        return payload
    entry = copy.deepcopy(payload)
    domain = entry.setdefault("domain", {})
    definition = task_definition(service.config, domain.get("kind"))
    if definition is None:
        fail("invalid_record", "工单类型未在 workflow 中声明")
    declared = definition.get("subject")
    subject = domain.get("subject")
    if declared and (
        not isinstance(subject, dict) or subject.get("material") != declared
    ):
        fail("invalid_record", "此工单类型必须针对「" + str(declared) + "」中的记录")
    reference = subject_ref(entry)
    if reference is not None:
        record = service.store.get_record(reference["material"], reference["id"])
        if record is not None:
            # The framework pins the version; a supplied value never counts.
            domain["subject_revision"] = record["_revision"]
    domain.update(dispatch_fields(definition))
    if definition.get("max_claims") is None:
        # Dispatch metadata is exactly what the ticket type declares.
        domain.pop("max_claims", None)
    return entry


def validate_outcome(config, material, record, status):
    """A ticket only accepts its own declared conclusions."""
    if ticket_material(config) != material or status in RESERVED_STATUSES:
        return
    definition = task_definition(config, (record.get("domain") or {}).get("kind"))
    if definition is None or status not in (definition.get("outcomes") or ()):
        fail("invalid_status", "此工单类型不接受该结论")


def validate_update(config, material, changes):
    """Framework-owned ticket fields are written at creation, never edited later.

    An in-place edit must not move a ticket's kind, target or dispatch mode:
    the record scope and the version pin both read them from the ticket.
    """
    if ticket_material(config) != material:
        return
    if isinstance(changes, dict) and set(changes) & set(FRAMEWORK_FIELDS):
        fail("invalid_record", "工单的类型、针对记录与派工方式只能由框架在创建时写入")


def check_pins(service, ref, execution):
    """A ticket's pinned input references must stay on their handed-over versions."""
    if not isinstance(ref, dict) or ticket_material(service.config) != ref.get("material"):
        return
    ticket = service.store.get_record(ref["material"], ref.get("id"))
    if not isinstance(ticket, dict):
        return
    pins = (ticket.get("domain") or {}).get("pins")
    if not isinstance(pins, dict):
        return
    for pin in pins.values():
        if not isinstance(pin, dict):
            fail("conflict", "工单钉住信息无效，请重新送交")
        material = pin.get("material")
        record_id = pin.get("id")
        if not isinstance(material, str) or not isinstance(record_id, str):
            fail("conflict", "工单钉住信息无效，请重新送交")
        current = service.store.get_record(material, record_id)
        if current is None or current.get("record_state") != ACTIVE:
            fail("conflict", "工单钉住的记录已不存在或已作废，请重新送交")
        if current.get("_revision") != pin.get("revision") and not written_by(current, execution):
            fail("conflict", "工单钉住的记录版本已经变化，请重新送交")


def check_subject_pin(service, ref, execution):
    """An old conclusion must not land on a subject version nobody re-sent.

    Only the executing assignee may conclude on a subject it rewrote itself,
    which lets a working draft advance inside one task while a read-only
    reviewer stays pinned to the version that was handed over.
    """
    if not isinstance(ref, dict) or ticket_material(service.config) != ref.get("material"):
        return
    ticket = service.store.get_record(ref["material"], ref["id"])
    subject = subject_ref(ticket)
    if subject is not None:
        pinned = (ticket.get("domain") or {}).get("subject_revision")
        current = service.store.get_record(subject["material"], subject["id"])
        if current is None or current.get("record_state") != ACTIVE:
            fail("conflict", "所针对的材料已不存在，请重新送交")
        if current["_revision"] != pinned and not written_by(current, execution):
            fail("conflict", "所针对的材料版本已经变化，请重新送交")
    check_pins(service, ref, execution)


def _ticket_id(command, *parts):
    return "task_" + digest([command["operation_id"], *parts])[:TICKET_ID_LENGTH]


def _open(service, command, acl, material, domain, record_id):
    synthetic = {
        **command,
        "record_id": record_id,
        "record_timestamps": 1,
        "record_actor": 1,
    }
    return service._entry(material, {"domain": domain}, acl, synthetic)


def _pinned_revision(service, subject, changed):
    """The version a new ticket pins, counting a write in this same command."""
    record = service.store.get_record(subject["material"], subject["id"])
    if (subject["material"], subject["id"]) in changed:
        return (record or {}).get("_revision", 0) + 1
    return (record or {}).get("_revision")


def _route_value(material, old, record, source):
    """Resolve one ``on_result.map`` source against the updated ticket record."""
    domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
    if source == "result":
        status = record.get("status")
        if not isinstance(status, str):
            fail("invalid_record", "工单没有可交接的结论")
        return status
    if source == "reason":
        note = record.get("status_note")
        if not isinstance(note, dict):
            note = old.get("status_note") if isinstance(old.get("status_note"), dict) else {}
        reason = note.get("reason")
        if reason is None:
            fail("invalid_record", "工单没有可交接的 status_note.reason")
        return reason
    if source == "subject":
        subject = subject_ref(record) or subject_ref(old)
        if subject is None:
            fail("invalid_record", "工单没有可交接的所针对记录")
        return subject
    if source == "parent":
        return {"material": material, "id": old["id"]}
    if source.startswith("input."):
        field = source[len("input."):]
        values = domain.get("input")
        if not isinstance(values, dict) or field not in values:
            fail("invalid_record", "工单输入缺少可交接字段: " + field)
        return values[field]
    if source.startswith("output."):
        field = source[len("output."):]
        values = domain.get("output")
        if not isinstance(values, dict) or field not in values:
            fail("invalid_record", "工单输出缺少可交接字段: " + field)
        return values[field]
    fail("invalid_record", "未知的工单交接来源: " + str(source))


def _handoff_ticket(service, command, acl, material, record, changed):
    old = service.store.get_record(material, record["id"])
    if not old or old.get("status") != "pending":
        return None
    kind = (record.get("domain") or {}).get("kind") or (old.get("domain") or {}).get("kind")
    definition = task_definition(service.config, kind)
    status = record.get("status")
    if definition is None or status not in (definition.get("outcomes") or ()):
        return None
    route = (definition.get("on_result") or {}).get(status)
    target = route_target(route)
    target_definition = task_definition(service.config, target)
    if not isinstance(target, str) or target_definition is None:
        # finish, wait and unmapped conclusions open nothing.
        return None
    domain = {"kind": target}
    subject = subject_ref(record) or subject_ref(old)
    if subject is not None:
        domain["subject"] = dict(subject)
        revision = _pinned_revision(service, subject, changed)
        if revision is not None:
            domain["subject_revision"] = revision
    reason = (record.get("status_note") or old.get("status_note") or {}).get("reason")
    if isinstance(reason, str) and reason.strip():
        domain["summary"] = reason
    domain["parent"] = {"material": material, "id": old["id"]}
    mapping = route_map(route)
    if mapping:
        target_input = target_definition.get("input")
        if not isinstance(target_input, dict):
            fail("invalid_record", "目标工单类型未声明输入字段")
        mapped = {}
        for field, source in mapping.items():
            if field not in target_input:
                fail("invalid_record", "目标工单输入未声明字段: " + str(field))
            mapped[field] = copy.deepcopy(
                _route_value(material, old, record, source)
            )
        domain["input"] = mapped
    domain.update(dispatch_fields(target_definition))
    return _open(service, command, acl, material, domain, _ticket_id(command, "next", old["id"]))


def _watcher_ticket(service, command, acl, ticket_material, source_material, watcher_id, watcher, record, changed):
    definition = task_definition(service.config, watcher.get("open"))
    if definition is None:
        return None
    rule = {"material": watcher.get("material"), "where": watcher.get("where") or {}}
    stored = service.store.get_record(source_material, record["id"])
    previous = stored
    if previous is None:
        # A replacement successor continues its predecessor's condition entry.
        replaces = record.get("replaces")
        if (
            isinstance(replaces, dict)
            and replaces.get("material") == source_material
            and isinstance(replaces.get("id"), str)
        ):
            previous = service.store.get_record(source_material, replaces["id"])
    if not matching(rule, record) or matching(rule, previous):
        return None
    subject = {"material": source_material, "id": record["id"]}
    domain = {
        "kind": watcher["open"],
        "subject": subject,
        "subject_revision": _pinned_revision(service, subject, changed),
    }
    domain.update(dispatch_fields(definition))
    return _open(
        service, command, acl, ticket_material, domain,
        _ticket_id(command, "watch", watcher_id, record["id"]),
    )


def follow_up_tickets(service, command, acl, records):
    """Open the tickets this confirmed submission calls for.

    Only the submission's own records are scanned, so a ticket opened here
    never opens another one in the same transaction.
    """
    value = spec(service.config)
    if value is None:
        return []
    material = value["material"]
    watchers = value.get("watchers") if isinstance(value.get("watchers"), dict) else {}
    changed = {(name, record["id"]) for name, _, record in records}
    opened = []
    for name, owner, record in list(records):
        if owner != "shared":
            continue
        if name == material:
            ticket = _handoff_ticket(service, command, acl, material, record, changed)
            if ticket is not None:
                opened.append(ticket)
        for watcher_id, watcher in watchers.items():
            if not isinstance(watcher, dict) or watcher.get("material") != name:
                continue
            ticket = _watcher_ticket(
                service, command, acl, material, name, watcher_id, watcher, record, changed
            )
            if ticket is not None:
                opened.append(ticket)
    return [(material, "shared", ticket) for ticket in opened]
