"""Small deterministic trigger identities inside the existing state transaction.

Scientific content stays in materials.  These records only remember which
confirmed entry into a condition produced which finite execution slots.
"""

from __future__ import annotations

from bisect import bisect_left
import copy
from contextlib import closing
from itertools import islice
import json

from cordate.errors import ResearchError
from cordate.util import digest
from .permissions import matches


TRIGGER_PAGE_COMMAND = "sync_trigger_page"
TRIGGER_PAGE_KEY = "trigger_scan/1"
TRIGGER_PAGE_RECORDS = 2048
TRIGGER_LOOKUP_BATCH = 256
TRIGGER_LOOKUP_BODY_CHARS = 1024 * 1024


def source_key(trigger_id, material, record_id):
    return digest([trigger_id, material, record_id])


def slot_key(event_id, role_id, index):
    return digest([event_id, role_id, index])


def slot_label(role_id, index):
    return f"{role_id}:{index}"


def task_result_matches(record, rule):
    if "field" in rule:
        value = record.get("domain", {}).get(rule["field"])
        outcomes, writer = rule["values"], record.get("updated_by", {})
    else:
        value = record.get("status")
        outcomes, writer = rule.get("status_in", ()), record.get("_status_writer") or {}
    writers = rule.get("writer_roles", ())
    return value in outcomes and (not writers or writer.get("role_id") in writers)


def matching(rule, record):
    where = rule.get("where", {})
    return bool(
        record
        and record.get("record_type") != "board_internal"
        and not record.get("board_removed") and not record.get("board_anchor")
        and ("record_state" in where or record.get("record_state") == "active")
        and matches(record, where)
    )


def _trigger_event(event_id, trigger_id, rule, record, revision):
    return {
        "id": event_id,
        "trigger_id": trigger_id,
        "source": {"material": rule["material"], "id": record["id"]},
        "source_revision": revision,
        "source_state": record["record_state"],
        "roles": copy.deepcopy(rule["roles"]),
        "closed": {},
    }


def register_event(control, trigger_id, rule, record, revision):
    identity = source_key(trigger_id, rule["material"], record["id"])
    event_id = digest([identity, revision])
    events = control.setdefault("trigger_events", {})
    if record.get("record_state") == "proposal":
        prior = control.get("trigger_sources", {}).get(identity)
        if prior and prior != event_id and prior in events:
            events[prior]["superseded"] = True
    events.setdefault(event_id, _trigger_event(event_id, trigger_id, rule, record, revision))
    control.setdefault("trigger_sources", {})[identity] = event_id
    return event_id


def record_events(service, control, records, discussions=None):
    """Return a changed control snapshot only for a confirmed condition entry."""
    changed = False
    for material, owner, record in records:
        if owner != "shared":
            continue
        old = service.store.get_record(material, record["id"])
        for trigger_id, rule in service.config.raw.get("triggers", {}).items():
            if rule["material"] == material and old and old.get("record_state") == "proposal" and matching(rule, old) and not matching(rule, record):
                identity = source_key(trigger_id, material, record["id"])
                event_id = control.get("trigger_sources", {}).get(identity)
                event = control.get("trigger_events", {}).get(event_id)
                if event and not event.get("superseded"):
                    event["superseded"] = True
                    changed = True
            if (
                rule["material"] == material
                and matching(rule, record)
                and (not matching(rule, old) or record.get("record_state") == "proposal"
                     and record.get("proposal_revision") != (old or {}).get("proposal_revision"))
            ):
                changed = True
                revision = (old or {}).get("_revision", 0) + 1
                event_id = register_event(control, trigger_id, rule, record, revision)
                if rule.get("discussion"):
                    author = record.get("updated_by") or record.get("author", {})
                    if author.get("kind") == "instance":
                        control["trigger_events"][event_id].setdefault("requester", author)
                    if discussions is not None:
                        discussions.append(event_id)
    return control if changed else None


def missing_sources(service, control):
    seen = control.get("trigger_sources", {})
    for trigger_id, rule in service.config.raw.get("triggers", {}).items():
        for record in service.store.iter_records(rule["material"]):
            if (
                matching(rule, record)
                and source_key(trigger_id, rule["material"], record["id"]) not in seen
            ):
                yield trigger_id, rule, record


def trigger_scan_boundary(service):
    publication = service.store.get_shared("config_publication") or {}
    # Returning to the same configuration publishes a different signed bundle.
    return [service.common_version, publication.get("sha256")]


def trigger_scan_progress(service, boundary):
    progress = service.store.get_shared(TRIGGER_PAGE_KEY)
    return progress if progress and progress.get("boundary") == boundary else None


def trigger_needs_pages(service):
    remaining = TRIGGER_PAGE_RECORDS
    for rule in service.config.raw.get("triggers", {}).values():
        count = service.store.db.execute("""SELECT count(*) FROM (SELECT id FROM records
            WHERE material=? AND owner='shared' LIMIT ?)""", (rule["material"], remaining + 1)).fetchone()[0]
        remaining -= count + 1
        if remaining < 0:
            return True
    return False


def _scan_trigger_rows(state, name, rule, rows):
    seen = state["trigger_sources"]
    created = 0
    for row in rows:
        if source_key(name, rule["material"], row["id"]) not in seen:
            record = json.loads(row["body"])
            if matching(rule, record):
                register_event(state, name, rule, record, row["revision"])
                created += 1
    return created


def _scan_trigger_batch(state, name, rule, rows, identities):
    seen = state["trigger_sources"]
    events = state["trigger_events"]
    pending = []
    for row in rows:
        identity = identities[row["id"]]
        if identity in seen.values_read:
            # A preceding legacy body with a different ID can register this source.
            continue
        record = json.loads(row["body"])
        if matching(rule, record):
            if record.get("id") != row["id"]:
                # Older snapshots did not enforce that these identities match.
                return _scan_trigger_rows(state, name, rule, rows)
            revision = row["revision"]
            event_id = digest([identity, revision])
            pending.append((identity, event_id, record, revision))

    # A source already recorded in either layout stays untouched. An existing
    # event with no source index entry retains its slots and gains that entry.
    # Keep the original JSON of loaded events for change detection.
    known_events = events.lookup_batch((event_id for _, event_id, _, _ in pending), read_values=True)
    for identity, event_id, record, revision in pending:
        if event_id not in known_events:
            events[event_id] = _trigger_event(event_id, name, rule, record, revision)
            known_events.add(event_id)
        seen[identity] = event_id
    return len(pending)


def _trigger_lookup_batches(rows):
    batch = []
    body_chars = 0
    for row in rows:
        length = len(row["body"])
        if batch and body_chars + length > TRIGGER_LOOKUP_BODY_CHARS:
            yield batch
            batch = []
            body_chars = 0
        batch.append(row)
        body_chars += length
        # Even an oversized body is handled on its own before reading another.
        if len(batch) == TRIGGER_LOOKUP_BATCH or body_chars >= TRIGGER_LOOKUP_BODY_CHARS:
            yield batch
            batch = []
            body_chars = 0
    if batch:
        yield batch


def _scan_trigger_ids(service, state, name, rule, ids):
    material = rule["material"]
    identities = {record_id: source_key(name, material, record_id) for record_id in ids}
    seen = state["trigger_sources"]
    known = set()
    candidates = iter(identities.values())
    while batch := tuple(islice(candidates, TRIGGER_LOOKUP_BATCH)):
        known.update(seen.lookup_batch(batch))
    if len(known) == len(ids):
        return 0

    def scan(predicate, parameters):
        created = 0
        with closing(service.store.db.execute(
            "SELECT id,body,revision FROM records WHERE material=? AND owner='shared' AND "
            + predicate + " ORDER BY id", (material, *parameters),
        )) as rows:
            for batch in _trigger_lookup_batches(rows):
                created += _scan_trigger_batch(state, name, rule, batch, identities)
        return created

    if not known:
        return scan("id BETWEEN ? AND ?", (ids[0], ids[-1]))
    created = 0
    wanted = (record_id for record_id in ids if identities[record_id] not in known)
    while parameters := tuple(islice(wanted, TRIGGER_LOOKUP_BATCH)):
        marks = ",".join("?" for _ in parameters)
        created += scan(f"id IN ({marks})", parameters)
    return created


def trigger_scan_page(service, state, cursor):
    """Visits at most one bounded page of confirmed source rows and rule transitions."""
    rules = service.config.raw.get("triggers", {})
    names = sorted(rules)
    rule_name, after = cursor if cursor is not None else (None, None)
    index = bisect_left(names, rule_name) if rule_name is not None else 0
    remaining = TRIGGER_PAGE_RECORDS
    created = 0
    while index < len(names):
        name = names[index]
        rule = rules[name]
        if remaining == 0:
            return created, [name, after]
        # Charge each completed rule so empty materials cannot make a page unbounded.
        limit = remaining + 1
        where = "" if after is None else " AND id>?"
        params = (rule["material"],) if after is None else (rule["material"], after)
        rows = service.store.db.execute(
            "SELECT id FROM records WHERE material=? AND owner='shared'" + where +
            " ORDER BY id LIMIT ?", (*params, limit),
        )
        with closing(rows):
            selected = tuple(row[0] for row in islice(rows, remaining))
            more = len(selected) == remaining and rows.fetchone() is not None
        if selected:
            created += _scan_trigger_ids(service, state, name, rule, selected)
            if more:
                return created, [name, selected[-1]]
            remaining -= len(selected)
        remaining = max(0, remaining - 1)
        index += 1
        after = None
    return created, None


def sync_trigger_page(service, state, command):
    boundary = trigger_scan_boundary(service)
    progress = trigger_scan_progress(service, boundary)
    cursor = progress["next"] if progress else None
    if (set(command) != {"kind", "view", "boundary", "cursor"} or command.get("boundary") != boundary
            or command.get("cursor") != cursor or (progress and cursor is None)):
        raise ResearchError("trigger_page_changed", "Trigger scan changed before the requested page")
    created, following = trigger_scan_page(service, state, cursor)
    return {"boundary": boundary, "next": following}, {"created": created, "complete": following is None}


def rule_enabled(config, event, *, allow_resolved=False):
    if not event or (event.get("superseded") and not (allow_resolved and event.get("resolution"))):
        return False
    rule = config.raw.get("triggers", {}).get(event["trigger_id"])
    return rule is not None and rule["material"] == event["source"]["material"]


def validate_slot(service, control, command):
    """Validate the supplied slot against shared configuration and occurrence."""
    binding = command.get("trigger")
    if binding is None:
        return None
    if not isinstance(binding, dict) or set(binding) != {
        "event_id",
        "index",
        "attempt",
    }:
        raise ResearchError("invalid_trigger", "Invalid trigger slot binding")
    event = control.get("trigger_events", {}).get(binding["event_id"])
    if not event:
        raise ResearchError("invalid_trigger", "Trigger occurrence is not confirmed")
    if not rule_enabled(service.config, event):
        raise ResearchError("trigger_disabled", "Trigger rule is no longer enabled")
    role_id = command["role_id"]
    index, attempt = binding["index"], binding["attempt"]
    if (
        type(index) is not int
        or index < 0
        or index >= event["roles"].get(role_id, 0)
        or type(attempt) is not int
        or attempt < 0
        or command.get("task_ref") != event["source"]
        or command.get("task_key") != slot_key(event["id"], role_id, index)
    ):
        raise ResearchError(
            "invalid_trigger", "Trigger target or source does not match"
        )
    closed = event.get("closed", {}).get(slot_label(role_id, index))
    if closed and not (
        closed["instance_id"] == command["instance_id"]
        and closed["node_id"] == command["node_id"]
        and attempt > closed["attempt"]
    ):
        raise ResearchError("trigger_completed", "This trigger slot has already ended")
    return event


def close_claim(control, claim):
    binding = claim.get("trigger")
    if not binding:
        return
    event = control.get("trigger_events", {}).get(binding["event_id"])
    if event:
        event.setdefault("closed", {})[
            slot_label(claim["role_id"], binding["index"])
        ] = {
            "instance_id": claim["instance_id"],
            "node_id": claim["node_id"],
            "attempt": binding["attempt"],
        }
