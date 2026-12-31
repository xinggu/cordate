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
FRAMEWORK_FIELDS = (
    "kind",
    "subject",
    "subject_revision",
    "dispatch_mode",
    "max_claims",
    "parent",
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
    if subject is None:
        return
    pinned = (ticket.get("domain") or {}).get("subject_revision")
    current = service.store.get_record(subject["material"], subject["id"])
    if current is None or current.get("record_state") != ACTIVE:
        fail("conflict", "所针对的材料已不存在，请重新送交")
    if current["_revision"] != pinned and not written_by(current, execution):
        fail("conflict", "所针对的材料版本已经变化，请重新送交")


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


def _handoff_ticket(service, command, acl, material, record, changed):
    old = service.store.get_record(material, record["id"])
    if not old or old.get("status") != "pending":
        return None
    kind = (record.get("domain") or {}).get("kind") or (old.get("domain") or {}).get("kind")
    definition = task_definition(service.config, kind)
    status = record.get("status")
    if definition is None or status not in (definition.get("outcomes") or ()):
        return None
    target = (definition.get("on_result") or {}).get(status)
    if not isinstance(target, str) or task_definition(service.config, target) is None:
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
    domain.update(dispatch_fields(task_definition(service.config, target)))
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
