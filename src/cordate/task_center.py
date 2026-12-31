"""Read-only task center projections over confirmed state control rows.

This module is a projection only: it does not add a second task engine, does
not write SQLite rows, and does not mutate control state.  A top-level task is
one source record in a shared state material that has one or more stored
``trigger_events``.  Multiple trigger rules and seats for the same source
record belong to the same task.

Permissions
-----------
Operators (``kind == "user"`` with ``admin is True``; the existing runtime test
fixtures also use ``kind == "operator"`` with ``admin is True``) may read every
shared source record.  Other principals go through ``state._guard(principal)``
and ``acl.read(material, record)``.  All record-derived display content (title,
summary, requirements, raw status, domain fields) comes from that permission
projection, so unreadable materials, records and fields never enter a response.

Status normalization
--------------------
``normalize_status`` is pure and deterministic.  For a task with multiple
occurrences, current events are those without ``superseded``; if every event is
superseded, the latest event by ``(source_revision, event_id)`` is used and a
non-terminal result is reported as ``cancelled`` (reason ``superseded``).

Per-seat rules, in precedence order:

1. A source record with ``record_state == "void"`` makes the whole task
   ``cancelled`` (reason ``record_void``).
2. For a seat, ``execution_unknown`` (a local execution with status
   ``unknown``) has precedence over the seat's claim and shared grant so a
   restarted/unconfirmed execution surfaces as ``needs_attention`` instead of
   looking healthy.
3. A local execution in ``admitting/prepared/starting/running/stopping/
   settling``, or a shared execution that is neither ``finished`` nor
   ``fenced``, or a live claim -> ``active``.
4. A bound local instance with ``feedback_incomplete`` or a ``driver_blocks``
   entry -> ``needs_attention``; an instance in ``waiting_feedback`` or
   ``waiting_discussion`` -> ``waiting``.
5. An occurrence result (``event["results"][slot]`` or ``event["resolution"]``)
   is mapped:
   ``accepted/verified`` -> completed/accepted;
   ``done/complete/completed/finished/passed/correct`` -> completed/done;
   ``rejected`` or ``rejected_*`` -> needs_attention/rejected;
   ``needs_revision/revise/minor_fixes/critically_flawed`` ->
   needs_attention/needs_revision;
   ``blocked/failed`` -> needs_attention with no outcome;
   ``cancelled/withdrawn/abandoned`` -> cancelled/cancelled.
6. A seat that is closed (``event["closed"][slot]``) or carries an
   unrecognized result without a recognized terminal outcome -> ``unknown``.
   Closed seats are never treated as successful.
7. An open seat without a claim, active execution or waiting instance ->
   ``pending`` (reason ``awaiting_claim``).
8. When no active execution exists and the source record is ``active`` or
   ``proposal``, a source record status from the same mapping (completed,
   failure/revision, or cancelled classes) contributes a task-level fallback
   candidate.

Top-level aggregation ranks candidates by
``active > needs_attention > waiting > completed/cancelled > pending > unknown``.
When both ``completed`` and ``cancelled`` tie, ``completed`` wins.  The chosen
candidate supplies the outcome and reason; ``counts_by_status`` keeps the
distribution of evaluated signals for detail views.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
import copy
from contextlib import nullcontext
import json

from .errors import ResearchError
from .state.triggers import slot_key, slot_label
from .task_requirements import (
    DISPATCH_MODES,
    claimable_group,
    effective_capabilities,
    group_eligibility,
    requirements_from_record,
)
from .util import canonical_json, digest, utc_now


NORMALIZED_STATES = (
    "pending",
    "active",
    "waiting",
    "needs_attention",
    "completed",
    "cancelled",
    "unknown",
)

TASK_ID_PREFIX = "task_"
_CURSOR_VERSION = 1
_CURSOR_SORT = "updated_desc_task_id_desc"
_MAX_FIELDS = 40
_MAX_LIMIT = 100
_DEFAULT_LIMIT = 30

_KIND_LABELS = {"review": "审核任务", "task": "研究任务"}
_KIND_ORDER = ("review", "task")
_DISPATCH_LABELS = {"active_trigger": "主动触发", "passive_claim": "被动申领"}

_ACTIVE_LOCAL_STATES = frozenset({
    "admitting",
    "prepared",
    "starting",
    "running",
    "stopping",
    "settling",
})
_KNOWN_LOCAL_STATES = _ACTIVE_LOCAL_STATES | frozenset({"finished", "rejected", "unknown"})
_ACTIVE_INSTANCE_STATES = _ACTIVE_LOCAL_STATES | frozenset({"unknown"})

_COMPLETED_OUTCOMES = {
    "accepted": "accepted",
    "verified": "accepted",
    "done": "done",
    "complete": "done",
    "completed": "done",
    "finished": "done",
    "passed": "done",
    "correct": "done",
}
_REVISION_OUTCOMES = {
    "needs_revision": "needs_revision",
    "revise": "needs_revision",
    "minor_fixes": "needs_revision",
    "critically_flawed": "needs_revision",
}
_FAILED_STATUSES = frozenset({"blocked", "failed"})
_CANCELLED_STATUSES = frozenset({"cancelled", "withdrawn", "abandoned"})

_STATUS_RANK = {
    "active": 0,
    "needs_attention": 1,
    "waiting": 2,
    "completed": 3,
    "cancelled": 3,
    "pending": 4,
    "unknown": 5,
}

_TITLE_DOMAIN_FIELDS = (
    "title",
    "goal",
    "task",
    "question",
    "statement",
    "body",
    "name",
    "summary",
    "description",
)

_LOCAL_EXEC_QUERY = """SELECT key,
    json_extract(value,'$.status'),
    json_extract(value,'$.instance_id'),
    json_extract(value,'$.spec.role_id'),
    json_extract(value,'$.started_at'),
    json_extract(value,'$.usage.tokens'),
    json_extract(value,'$.usage.execution_seconds'),
    json_extract(value,'$.accounting_pending'),
    json_extract(value,'$.spec.trigger.event_id'),
    json_extract(value,'$.spec.trigger.index'),
    json_extract(value,'$.spec.task_ref.material'),
    json_extract(value,'$.spec.task_ref.id')
    FROM local WHERE namespace='executions' """


# ---------------------------------------------------------------------------
# Public identifiers


def encode_task_id(material: str, record_id: str) -> str:
    """Return a URL-safe, reversible task identifier for one source record."""
    if (
        not isinstance(material, str)
        or not material
        or not isinstance(record_id, str)
        or not record_id
    ):
        raise ResearchError(
            "invalid_task_id", "Task identifiers require nonempty material and record id"
        )
    payload = json.dumps(
        [material, record_id], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return TASK_ID_PREFIX + token


def decode_task_id(task_id: str) -> tuple[str, str]:
    """Decode a task identifier, accepting unpadded or correctly padded input."""
    if (
        not isinstance(task_id, str)
        or not task_id.startswith(TASK_ID_PREFIX)
        or len(task_id) > 8192
    ):
        raise ResearchError("invalid_task_id", "Invalid task identifier")
    token = task_id[len(TASK_ID_PREFIX) :]
    core = token.rstrip("=")
    if not core or len(core) % 4 == 1:
        raise ResearchError("invalid_task_id", "Invalid task identifier")
    allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    if any(character not in allowed for character in core):
        raise ResearchError("invalid_task_id", "Invalid task identifier")
    padded = core + "=" * (-len(core) % 4)
    try:
        decoded = base64.b64decode(
            padded.encode("ascii"), altchars=b"-_", validate=True
        )
        value = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError):
        raise ResearchError("invalid_task_id", "Invalid task identifier") from None
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(part, str) and part for part in value)
    ):
        raise ResearchError("invalid_task_id", "Invalid task identifier")
    return value[0], value[1]


# ---------------------------------------------------------------------------
# Pure status normalization


def _candidate(status, outcome, reason_code, reason_params=None):
    return {
        "status": status,
        "outcome": outcome,
        "reason_code": reason_code,
        "reason_params": dict(reason_params or {}),
    }


def _map_outcome(value):
    """Map a raw result/status value to ``(normalized_status, outcome)``."""
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if not key:
        return None
    if key in _COMPLETED_OUTCOMES:
        return ("completed", _COMPLETED_OUTCOMES[key])
    if key == "rejected" or key.startswith("rejected_"):
        return ("needs_attention", "rejected")
    if key in _REVISION_OUTCOMES:
        return ("needs_attention", _REVISION_OUTCOMES[key])
    if key in _FAILED_STATUSES:
        return ("needs_attention", None)
    if key in _CANCELLED_STATUSES:
        return ("cancelled", "cancelled")
    return None


def _empty_counts():
    return {state: 0 for state in NORMALIZED_STATES}


def _source_tuple(value):
    if isinstance(value, dict):
        material, record_id = value.get("material"), value.get("id")
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        material, record_id = value
    else:
        return None
    if (
        isinstance(material, str)
        and material
        and isinstance(record_id, str)
        and record_id
    ):
        return material, record_id
    return None


def _event_sort_key(event):
    revision = event.get("source_revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        revision = -1
    return revision, str(event.get("id") or "")


def _event_seats(event):
    event_id = event.get("id")
    event_id = event_id if isinstance(event_id, str) and event_id else ""
    roles = event.get("roles") if isinstance(event.get("roles"), dict) else {}
    seats = []
    for role_id in sorted(roles, key=str):
        if not isinstance(role_id, str) or not role_id:
            continue
        count = roles[role_id]
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            continue
        for index in range(count):
            key = slot_key(event_id, role_id, index) if event_id else f"{role_id}:{index}"
            seats.append({
                "task_key": key,
                "event_id": event_id,
                "role_id": role_id,
                "index": index,
                "label": f"{role_id}:{index}",
            })
    return seats


def _collect_claim_entries(claims):
    entries = []
    if isinstance(claims, Mapping):
        items = claims.items()
    else:
        items = []
        for value in claims or ():
            if not isinstance(value, dict):
                continue
            key = value.get("task_key")
            if not isinstance(key, str):
                trigger = value.get("trigger") if isinstance(value.get("trigger"), dict) else {}
                event_id = trigger.get("event_id")
                role_id = value.get("role_id")
                index = trigger.get("index")
                if (
                    isinstance(event_id, str)
                    and isinstance(role_id, str)
                    and isinstance(index, int)
                    and not isinstance(index, bool)
                ):
                    key = slot_key(event_id, role_id, index)
            items.append((key, value))
    for key, claim in items:
        if isinstance(claim, dict):
            entries.append((key if isinstance(key, str) else None, claim))
    return entries


def _collect_execution_entries(executions):
    entries = []
    if isinstance(executions, Mapping):
        items = executions.items()
    else:
        items = (
            (value.get("execution_id") if isinstance(value, dict) else None, value)
            for value in executions or ()
        )
    for key, execution in items:
        if not isinstance(execution, dict):
            continue
        execution_id = execution.get("execution_id") or key
        if not isinstance(execution_id, str):
            execution_id = str(execution_id) if execution_id is not None else None
        seat_key = execution.get("task_key")
        if not isinstance(seat_key, str):
            seat_key = None
        if seat_key is None:
            trigger = execution.get("trigger") if isinstance(execution.get("trigger"), dict) else {}
            event_id = trigger.get("event_id")
            index = trigger.get("index")
            role_id = execution.get("role_id")
            if (
                isinstance(event_id, str)
                and isinstance(role_id, str)
                and isinstance(index, int)
                and not isinstance(index, bool)
            ):
                seat_key = slot_key(event_id, role_id, index)
        entries.append({
            "id": execution_id,
            "execution": execution,
            "task_key": seat_key,
        })
    return entries


def _collect_local_entries(local_executions):
    result = {}
    if isinstance(local_executions, Mapping):
        items = local_executions.items()
    elif local_executions:
        items = (
            ((value.get("execution_id") or value.get("id")), value)
            for value in local_executions
            if isinstance(value, dict)
        )
    else:
        items = ()
    for key, value in items:
        execution_id = key if isinstance(key, str) else None
        if execution_id is None and isinstance(value, dict):
            execution_id = value.get("execution_id") or value.get("id")
        if not isinstance(execution_id, str) or not execution_id:
            continue
        if isinstance(value, str):
            result[execution_id] = {"execution_id": execution_id, "status": value}
        elif isinstance(value, dict):
            result[execution_id] = {"execution_id": execution_id, **value}
    return result


def _local_seat_key(local):
    if not isinstance(local, dict):
        return None
    if isinstance(local.get("task_key"), str):
        return local["task_key"]
    trigger = local.get("trigger") if isinstance(local.get("trigger"), dict) else {}
    event_id = local.get("trigger_event_id") or trigger.get("event_id")
    index = local.get("trigger_index")
    if index is None:
        index = trigger.get("index")
    role_id = local.get("role_id")
    if (
        isinstance(event_id, str)
        and isinstance(role_id, str)
        and isinstance(index, int)
        and not isinstance(index, bool)
    ):
        return slot_key(event_id, role_id, index)
    return None


def _collect_instance_entries(instances):
    if isinstance(instances, Mapping):
        values = list(instances.values())
    else:
        values = list(instances or ())
    entries = []
    for value in values:
        if not isinstance(value, dict):
            continue
        instance_id = value.get("instance_id")
        trigger = value.get("trigger") if isinstance(value.get("trigger"), dict) else {}
        event_id = trigger.get("event_id")
        index = trigger.get("index")
        role_id = value.get("role_id")
        seat_key = None
        if (
            isinstance(event_id, str)
            and isinstance(role_id, str)
            and isinstance(index, int)
            and not isinstance(index, bool)
        ):
            seat_key = slot_key(event_id, role_id, index)
        entries.append({
            "id": instance_id if isinstance(instance_id, str) else None,
            "instance": value,
            "task_key": seat_key,
            "task_ref": _source_tuple(value.get("task_ref")),
        })
    return entries


def _collect_driver_blocks(driver_blocks):
    if not driver_blocks:
        return set()
    if isinstance(driver_blocks, Mapping):
        return {key for key, value in driver_blocks.items() if value and isinstance(key, str)}
    if isinstance(driver_blocks, str):
        return {driver_blocks}
    blocked = set()
    for item in driver_blocks:
        if isinstance(item, str):
            blocked.add(item)
        elif isinstance(item, dict):
            key = item.get("instance_id") or item.get("key")
            if isinstance(key, str):
                blocked.add(key)
    return blocked


def _instance_blocked(entry, blocked_ids):
    instance = entry["instance"]
    if instance.get("status") == "closed":
        return False
    instance_id = entry.get("id") or instance.get("instance_id")
    if isinstance(instance_id, str) and instance_id in blocked_ids:
        return True
    return bool(instance.get("driver_block") or instance.get("driver_blocks"))


def _classify_seat(
    event,
    seat,
    *,
    claim,
    exec_entries,
    instance_entries,
    local_by_id,
    blocked_ids,
    superseded,
):
    key = seat["task_key"]

    # 1. Unconfirmed local execution outranks claim/shared grant for this seat.
    for entry in exec_entries:
        local = local_by_id.get(entry.get("id"))
        if local and local.get("status") == "unknown":
            return _candidate(
                "needs_attention",
                None,
                "execution_unknown",
                {"execution_id": entry.get("id")},
            )

    # 2. Active local execution, shared grant, then live claim.
    for entry in exec_entries:
        local = local_by_id.get(entry.get("id"))
        status = local.get("status") if local else None
        if status in _ACTIVE_LOCAL_STATES:
            return _candidate(
                "active",
                None,
                "execution_active",
                {"execution_id": entry.get("id"), "state": status},
            )
    for entry in exec_entries:
        shared = entry.get("execution")
        if (
            isinstance(shared, dict)
            and not shared.get("finished")
            and not shared.get("fenced")
        ):
            return _candidate(
                "active",
                None,
                "execution_active",
                {"execution_id": entry.get("id")},
            )
    if isinstance(claim, dict):
        params = {"task_key": key}
        for field in ("role_id", "instance_id"):
            if isinstance(claim.get(field), str):
                params[field] = claim[field]
        return _candidate("active", None, "claim_active", params)

    # 3. Bound local instance attention / waiting states.
    for entry in instance_entries:
        instance = entry["instance"]
        if instance.get("status") == "closed":
            continue
        instance_id = entry.get("id") or instance.get("instance_id")
        if instance.get("status") == "feedback_incomplete":
            return _candidate(
                "needs_attention",
                None,
                "feedback_incomplete",
                {"instance_id": instance_id},
            )
        if _instance_blocked(entry, blocked_ids):
            return _candidate(
                "needs_attention",
                None,
                "driver_blocked",
                {"instance_id": instance_id},
            )
    for entry in instance_entries:
        instance = entry["instance"]
        if instance.get("status") in {"waiting_feedback", "waiting_discussion"}:
            return _candidate(
                "waiting",
                None,
                instance["status"],
                {"instance_id": entry.get("id") or instance.get("instance_id")},
            )

    # 4. Occurrence result (slot results first, then single-result resolution).
    results = event.get("results") if isinstance(event.get("results"), dict) else {}
    result = results.get(seat["label"])
    if result is None and event.get("resolution") is not None:
        result = event.get("resolution")
    if result is not None:
        raw_status = result.get("status") if isinstance(result, dict) else (
            result if isinstance(result, str) else None
        )
        mapped = _map_outcome(raw_status)
        params = {"slot": seat["label"]}
        if isinstance(raw_status, str):
            params["status"] = raw_status
        if mapped is not None:
            normalized, outcome = mapped
            if normalized == "completed":
                code = "result_accepted" if outcome == "accepted" else "result_done"
            elif normalized == "needs_attention":
                code = {
                    "rejected": "result_rejected",
                    "needs_revision": "result_needs_revision",
                }.get(outcome, "result_needs_attention")
            else:
                code = "result_cancelled"
            return _candidate(normalized, outcome, code, params)
        return _candidate("unknown", None, "unrecognized_result", params)

    # 5. Closed seats are settled but never assumed successful.
    closed = event.get("closed") if isinstance(event.get("closed"), dict) else {}
    if seat["label"] in closed:
        return _candidate(
            "unknown", None, "closed_without_result", {"slot": seat["label"]}
        )

    # 6. A superseded occurrence without a result is no longer pending.
    if superseded:
        return _candidate("cancelled", "cancelled", "superseded", {"slot": seat["label"]})

    # 7. An open seat nobody has claimed yet.
    return _candidate(
        "pending",
        None,
        "awaiting_claim",
        {"slot": seat["label"], "role_id": seat["role_id"]},
    )


def normalize_status(
    record=None,
    events=None,
    *,
    claims=None,
    executions=None,
    instances=None,
    local_executions=None,
    driver_blocks=None,
    source=None,
):
    """Return the deterministic normalized status for one task projection.

    ``record`` is the permission-projected source record, ``events`` the trigger
    events belonging to the task, ``claims``/``executions`` task-associated
    control rows, ``instances`` local runtime instances and ``local_executions``
    an optional mapping ``execution_id -> local projection``.  The function is
    pure: it performs no I/O and never mutates its arguments.

    The returned dict contains ``normalized``, ``outcome``, ``reason_code``,
    ``reason_params``, ``counts_by_status`` and ``seat_states`` (keyed by the
    deterministic seat task key).
    """
    counts = _empty_counts()
    seat_states = {}
    record = record if isinstance(record, dict) else None

    source_ref = _source_tuple(source)
    event_list = []
    for index, event in enumerate(events or ()):
        if not isinstance(event, dict):
            continue
        normalized = dict(event)
        if not isinstance(normalized.get("id"), str) or not normalized.get("id"):
            normalized["id"] = f"event:{index}"
        event_list.append(normalized)
    event_list.sort(key=_event_sort_key)

    if record and record.get("record_state") == "void":
        for event in event_list:
            for seat in _event_seats(event):
                seat_states[seat["task_key"]] = "cancelled"
        counts["cancelled"] = max(1, len(seat_states))
        return {
            "normalized": "cancelled",
            "outcome": "cancelled",
            "reason_code": "record_void",
            "reason_params": {},
            "counts_by_status": counts,
            "seat_states": seat_states,
        }

    current_events = [event for event in event_list if not event.get("superseded")]
    all_superseded = bool(event_list) and not current_events
    primary_events = (
        current_events
        if current_events
        else (event_list[-1:] if event_list else [])
    )
    event_by_id = {
        event["id"]: event for event in event_list if isinstance(event.get("id"), str)
    }

    seats_by_event = {id(event): _event_seats(event) for event in event_list}
    seat_task_keys = {
        seat["task_key"]
        for seats in seats_by_event.values()
        for seat in seats
    }
    primary_seat_keys = {
        seat["task_key"]
        for event in primary_events
        for seat in seats_by_event[id(event)]
    }
    unique_primary_seat = None
    if len(primary_seat_keys) == 1:
        unique_primary_seat = next(iter(primary_seat_keys))

    local_by_id = _collect_local_entries(local_executions)
    exec_entries = _collect_execution_entries(executions)
    for entry in exec_entries:
        if entry.get("task_key") in seat_task_keys:
            continue
        if entry.get("task_key") is None:
            execution = entry.get("execution")
            ref = _source_tuple(execution.get("task_ref")) if isinstance(execution, dict) else None
            if unique_primary_seat and source_ref and ref == source_ref:
                entry["task_key"] = unique_primary_seat
    known_exec_ids = {entry.get("id") for entry in exec_entries if entry.get("id")}
    for execution_id, local in local_by_id.items():
        if execution_id in known_exec_ids:
            continue
        seat_key = _local_seat_key(local)
        if seat_key is None and unique_primary_seat:
            ref = _source_tuple({
                "material": local.get("task_ref_material"),
                "id": local.get("task_ref_id"),
            })
            if source_ref and ref == source_ref:
                seat_key = unique_primary_seat
        exec_entries.append({
            "id": execution_id,
            "execution": None,
            "task_key": seat_key,
            "local": True,
        })

    claim_entries = _collect_claim_entries(claims)
    for index, (key, claim) in enumerate(claim_entries):
        if key in seat_task_keys:
            continue
        trigger = claim.get("trigger") if isinstance(claim.get("trigger"), dict) else {}
        event_id = trigger.get("event_id")
        index_value = trigger.get("index")
        role_id = claim.get("role_id")
        if (
            isinstance(event_id, str)
            and isinstance(role_id, str)
            and isinstance(index_value, int)
            and not isinstance(index_value, bool)
        ):
            derived = slot_key(event_id, role_id, index_value)
            if derived in seat_task_keys:
                claim_entries[index] = (derived, claim)
                continue
        if unique_primary_seat and source_ref:
            ref = _source_tuple(claim.get("task_ref"))
            if ref == source_ref:
                claim_entries[index] = (unique_primary_seat, claim)

    instance_entries = _collect_instance_entries(instances)
    for entry in instance_entries:
        if entry.get("task_key") in seat_task_keys:
            continue
        if unique_primary_seat and source_ref and entry.get("task_ref") == source_ref:
            entry["task_key"] = unique_primary_seat

    if source_ref is not None:
        # Accept full control/runtime collections as well as task-scoped ones:
        # drop rows that visibly belong to another source record.
        claim_entries = [
            (key, claim) for key, claim in claim_entries
            if (
                key in seat_task_keys
                or _source_tuple(claim.get("task_ref")) == source_ref
                or (
                    isinstance(claim.get("trigger"), dict)
                    and claim["trigger"].get("event_id") in event_by_id
                )
            )
        ]
        exec_entries = [
            entry for entry in exec_entries
            if (
                entry.get("task_key") in seat_task_keys
                or entry.get("local") is True
                or (
                    isinstance(entry.get("execution"), dict)
                    and (
                        _source_tuple(entry["execution"].get("task_ref")) == source_ref
                        or (
                            isinstance(entry["execution"].get("trigger"), dict)
                            and entry["execution"]["trigger"].get("event_id") in event_by_id
                        )
                    )
                )
            )
        ]
        instance_entries = [
            entry for entry in instance_entries
            if (
                entry.get("task_key") in seat_task_keys
                or entry.get("task_ref") == source_ref
                or (
                    isinstance(entry["instance"].get("trigger"), dict)
                    and entry["instance"]["trigger"].get("event_id") in event_by_id
                )
            )
        ]

    blocked_ids = _collect_driver_blocks(driver_blocks)

    claims_by_seat = {}
    for key, claim in claim_entries:
        if key in seat_task_keys and key not in claims_by_seat:
            claims_by_seat[key] = claim

    execs_by_seat = {}
    for entry in exec_entries:
        key = entry.get("task_key")
        if key in seat_task_keys:
            execs_by_seat.setdefault(key, []).append(entry)

    instances_by_seat = {}
    for entry in instance_entries:
        key = entry.get("task_key")
        if key in seat_task_keys:
            instances_by_seat.setdefault(key, []).append(entry)

    seat_results = {}
    for event in event_list:
        superseded = bool(event.get("superseded"))
        for seat in seats_by_event[id(event)]:
            key = seat["task_key"]
            result = _classify_seat(
                event,
                seat,
                claim=claims_by_seat.get(key),
                exec_entries=execs_by_seat.get(key, ()),
                instance_entries=instances_by_seat.get(key, ()),
                local_by_id=local_by_id,
                blocked_ids=blocked_ids,
                superseded=superseded,
            )
            seat_results[(id(event), key)] = result
            seat_states[key] = result["status"]

    candidates = []
    seen_primary_seats = set()
    for event in primary_events:
        for seat in seats_by_event[id(event)]:
            key = seat["task_key"]
            if key in seen_primary_seats:
                continue
            seen_primary_seats.add(key)
            candidate = dict(seat_results[(id(event), key)])
            candidate["scope"] = "seat"
            candidates.append(candidate)

    # Live claims on superseded/unmatched seats still make the task active.
    for key, claim in claim_entries:
        if key in primary_seat_keys:
            continue
        params = {"task_key": key} if key else {}
        for field in ("role_id", "instance_id"):
            if isinstance(claim.get(field), str):
                params[field] = claim[field]
        candidate = _candidate("active", None, "claim_active", params)
        candidate["scope"] = "claim"
        candidates.append(candidate)

    # Executions attached to superseded/unmatched seats still surface.
    seen_extra_executions = set()
    for entry in exec_entries:
        key = entry.get("task_key")
        if key in primary_seat_keys:
            continue
        execution_id = entry.get("id")
        if execution_id in seen_extra_executions:
            continue
        seen_extra_executions.add(execution_id)
        local = local_by_id.get(execution_id)
        local_status = local.get("status") if local else None
        shared = entry.get("execution")
        if local_status == "unknown":
            candidate = _candidate(
                "needs_attention",
                None,
                "execution_unknown",
                {"execution_id": execution_id},
            )
        elif local_status in _ACTIVE_LOCAL_STATES:
            candidate = _candidate(
                "active",
                None,
                "execution_active",
                {"execution_id": execution_id, "state": local_status},
            )
        elif (
            isinstance(shared, dict)
            and not shared.get("finished")
            and not shared.get("fenced")
        ):
            candidate = _candidate(
                "active",
                None,
                "execution_active",
                {"execution_id": execution_id},
            )
        else:
            continue
        candidate["scope"] = "execution"
        candidates.append(candidate)

    # Instances not already represented by a primary seat still count.
    consumed_instance_ids = {
        entry.get("id")
        for key in primary_seat_keys
        for entry in instances_by_seat.get(key, ())
    }
    for entry in instance_entries:
        instance = entry["instance"]
        if entry.get("id") in consumed_instance_ids:
            continue
        if instance.get("status") == "closed":
            continue
        if source_ref is not None:
            relevant = (
                entry.get("task_ref") == source_ref
                or entry.get("task_key") in seat_task_keys
            )
            if not relevant:
                continue
        instance_id = entry.get("id") or instance.get("instance_id")
        if instance.get("status") == "feedback_incomplete":
            candidate = _candidate(
                "needs_attention",
                None,
                "feedback_incomplete",
                {"instance_id": instance_id},
            )
        elif _instance_blocked(entry, blocked_ids):
            candidate = _candidate(
                "needs_attention",
                None,
                "driver_blocked",
                {"instance_id": instance_id},
            )
        elif instance.get("status") in {"waiting_feedback", "waiting_discussion"}:
            candidate = _candidate(
                "waiting",
                None,
                instance["status"],
                {"instance_id": instance_id},
            )
        else:
            continue
        candidate["scope"] = "instance"
        candidates.append(candidate)

    # Record status mapping is a fallback only when nothing is actively running.
    has_active_execution = any(
        candidate["status"] == "active" for candidate in candidates
    )
    if (
        not has_active_execution
        and record
        and record.get("record_state") in {"active", "proposal"}
    ):
        raw_status = record.get("status")
        mapped = _map_outcome(raw_status)
        if mapped is not None:
            normalized, outcome = mapped
            if not any(candidate["status"] == normalized for candidate in candidates):
                if normalized == "completed":
                    code = "record_status_completed"
                elif normalized == "cancelled":
                    code = "record_status_cancelled"
                else:
                    code = "record_status_needs_attention"
                candidate = _candidate(
                    normalized, outcome, code, {"status": raw_status}
                )
                candidate["scope"] = "record"
                candidates.append(candidate)

    if not candidates:
        if not event_list:
            return {
                "normalized": "unknown",
                "outcome": None,
                "reason_code": "no_events",
                "reason_params": {},
                "counts_by_status": counts,
                "seat_states": seat_states,
            }
        chosen = _candidate("unknown", None, "no_terminal_outcome", {})
    else:
        best_rank = min(_STATUS_RANK.get(c["status"], 5) for c in candidates)
        pool = [
            candidate
            for candidate in candidates
            if _STATUS_RANK.get(candidate["status"], 5) == best_rank
        ]
        if best_rank == 3 and any(c["status"] == "completed" for c in pool):
            chosen = next(c for c in pool if c["status"] == "completed")
        else:
            chosen = pool[0]

    if all_superseded and chosen["status"] in {"pending", "unknown"}:
        chosen = _candidate(
            "cancelled",
            "cancelled",
            "superseded",
            {"event_id": primary_events[-1].get("id")} if primary_events else {},
        )
        counts = _empty_counts()
        counts["cancelled"] = 1
    else:
        counts = _empty_counts()
        for candidate in candidates:
            if candidate["status"] in counts:
                counts[candidate["status"]] += 1

    return {
        "normalized": chosen["status"],
        "outcome": chosen.get("outcome"),
        "reason_code": chosen.get("reason_code"),
        "reason_params": dict(chosen.get("reason_params") or {}),
        "counts_by_status": counts,
        "seat_states": seat_states,
    }


# ---------------------------------------------------------------------------
# Eligibility evaluation


def _role_label(config, role_id):
    characters = getattr(config, "characters", None)
    character = characters.get(role_id) if isinstance(characters, dict) else None
    name = character.get("name") if isinstance(character, dict) else None
    if isinstance(name, str) and name.strip():
        return name
    return role_id if isinstance(role_id, str) else ""


def _error_code(exc):
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code else type(exc).__name__


def _dedupe_reasons(reasons):
    seen = set()
    result = []
    for reason in reasons:
        if not isinstance(reason, dict):
            continue
        code = reason.get("code")
        params = reason.get("params") if isinstance(reason.get("params"), dict) else {}
        try:
            key = (code, canonical_json(params))
        except (TypeError, ValueError, RecursionError):
            continue
        if key in seen:
            continue
        seen.add(key)
        result.append({"code": code, "params": copy.deepcopy(params)})
    return result


def _load_instances(runtime):
    if runtime is None:
        return [], None
    try:
        rows = runtime.list_instances(include_history=False)
        if rows is None:
            return [], None
        rows = list(rows)
    except Exception as exc:  # A failed runtime read degrades to eligibility unknown.
        return [], {"code": _error_code(exc)}
    return [row for row in rows if isinstance(row, dict)], None


def _group_availability(group, group_instances):
    if not isinstance(group, dict):
        return False
    active = sum(1 for row in group_instances if row.get("status") != "closed")
    if "count" in group:
        count = group.get("count")
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            return False
        if active < count:
            return True
        return any(row.get("status") == "idle" for row in group_instances)
    if "max_concurrent" in group:
        limit = group.get("max_concurrent")
        if limit is None:
            return True
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            return False
        return active < limit
    return False


def _is_idle_unbound_resident(instance):
    """Return whether an instance can actively claim a passive-claim task."""
    if not isinstance(instance, dict):
        return False
    # A resident instance in an unbound round (prepared/running) is exactly
    # where the claim tools can be called; it need not be idle between rounds.
    if instance.get("status") not in {"idle", "prepared"}:
        return False
    if instance.get("task_ref") or instance.get("trigger"):
        return False
    if instance.get("close_mode"):
        return False
    return True


def _passive_claim_availability(group, group_instances):
    """Return whether a claimable group currently has capacity for a passive claim.

    Resident ``count`` groups still require an idle unbound resident instance.
    Groups that opt into passive claiming through ``claimable: true`` report
    capacity from their non-closed instance count so the runner can create
    unbound claim work instances while room remains.
    """
    if not isinstance(group, dict) or not claimable_group(group):
        return False
    if "count" in group:
        count = group.get("count")
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            return False
        return any(_is_idle_unbound_resident(row) for row in group_instances)
    limit = group.get("max_concurrent")
    if limit is None:
        return True
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return False
    active = sum(
        1
        for row in group_instances
        if isinstance(row, dict) and row.get("status") != "closed"
    )
    return active < limit


class _GroupEvaluator:
    """Cache resolved group contracts and local instances for one projection."""

    def __init__(self, config, instances, runtime_error=None):
        self.config = config
        self.runtime_error = runtime_error
        groups = getattr(config, "groups", None)
        self.groups = groups if isinstance(groups, dict) else {}
        self.group_ids = sorted(self.groups, key=str)
        self.resolved = {}
        self.resolve_errors = {}
        self.capabilities = {}
        self.instances_by_group = {}
        for row in instances or ():
            if not isinstance(row, dict):
                continue
            group_id = row.get("group_id")
            if isinstance(group_id, str):
                self.instances_by_group.setdefault(group_id, []).append(row)
        for group_id in self.group_ids:
            group = self.groups.get(group_id)
            group = group if isinstance(group, dict) else {}
            try:
                resolved = config.resolve(group_id)
                if not isinstance(resolved, dict):
                    raise ResearchError("resolve_failed", "Resolved group is not an object")
                # Keep only the contract fields group_eligibility needs; prompts
                # and executor bindings never enter an eligibility projection.
                self.resolved[group_id] = {
                    "character": resolved.get("character") or group.get("character"),
                    "model": resolved.get("model"),
                    "executor": resolved.get("executor"),
                }
            except Exception as exc:
                self.resolve_errors[group_id] = _error_code(exc)
                self.resolved[group_id] = None
            try:
                self.capabilities[group_id] = effective_capabilities(config, group_id)
            except Exception:
                self.capabilities[group_id] = []


def _evaluate_eligibility(config, requirements, trigger_roles, evaluator):
    effective = dict(requirements)
    passive_claim = effective.get("dispatch_mode") == "passive_claim"
    base_allowed = list(requirements.get("allowed_roles") or [])
    force_unmatched = False
    force_reason = None
    if trigger_roles is not None:
        trigger_roles = {role for role in trigger_roles if isinstance(role, str) and role}
        if trigger_roles:
            if base_allowed:
                intersection = sorted(set(base_allowed) & trigger_roles)
                if intersection:
                    effective["allowed_roles"] = intersection
                else:
                    force_unmatched = True
                    effective["allowed_roles"] = sorted(trigger_roles)
                    force_reason = {
                        "code": "no_trigger_role_intersection",
                        "params": {
                            "trigger_roles": sorted(trigger_roles),
                            "allowed_roles": base_allowed,
                        },
                    }
            else:
                effective["allowed_roles"] = sorted(trigger_roles)
        else:
            effective["allowed_roles"] = base_allowed
    else:
        effective["allowed_roles"] = base_allowed

    candidates = []
    evaluation_error = bool(evaluator.runtime_error) or bool(evaluator.resolve_errors)
    for group_id in evaluator.group_ids:
        group = evaluator.groups.get(group_id)
        group = group if isinstance(group, dict) else {}
        fallback_role = group.get("character") if isinstance(group.get("character"), str) else ""
        capabilities = evaluator.capabilities.get(group_id, [])
        if group_id in evaluator.resolve_errors:
            resolve_reasons = [{
                "code": "resolve_failed",
                "params": {
                    "group": group_id,
                    "error": evaluator.resolve_errors[group_id],
                },
            }]
            if passive_claim and not claimable_group(group):
                resolve_reasons.append({
                    "code": "claim_not_enabled",
                    "params": {"group": group_id},
                })
            candidates.append({
                "group_id": group_id,
                "role_id": fallback_role,
                "role_label": _role_label(config, fallback_role),
                "model": None,
                "executor": None,
                "matched": False,
                "available": False,
                "effective_capabilities": list(capabilities),
                "reasons": _dedupe_reasons(resolve_reasons),
            })
            continue
        resolved = evaluator.resolved.get(group_id) or {}
        try:
            result = group_eligibility(config, group_id, effective, resolved=resolved)
        except Exception as exc:
            evaluation_error = True
            candidates.append({
                "group_id": group_id,
                "role_id": fallback_role,
                "role_label": _role_label(config, fallback_role),
                "model": resolved.get("model"),
                "executor": resolved.get("executor"),
                "matched": False,
                "available": False,
                "effective_capabilities": list(capabilities),
                "reasons": [{
                    "code": "eligibility_error",
                    "params": {"group": group_id, "error": _error_code(exc)},
                }],
            })
            continue
        role_id = result.get("role_id") or resolved.get("character") or fallback_role
        matched = bool(result.get("matched"))
        reasons = [
            reason for reason in (result.get("reasons") or ()) if isinstance(reason, dict)
        ]
        if force_unmatched and matched:
            matched = False
            reasons.append(copy.deepcopy(force_reason))
        if passive_claim and not claimable_group(group):
            # Keep the capability/model/executor match details from
            # group_eligibility, but this group has not enabled passive
            # claiming.
            matched = False
            reasons.append({
                "code": "claim_not_enabled",
                "params": {"group": group_id},
            })
        if evaluator.runtime_error is not None:
            capacity = False
        elif passive_claim:
            capacity = _passive_claim_availability(
                group, evaluator.instances_by_group.get(group_id, [])
            )
        else:
            capacity = _group_availability(
                group, evaluator.instances_by_group.get(group_id, [])
            )
        if passive_claim:
            reasons = _dedupe_reasons(reasons)
        available = bool(matched and capacity)
        result_capabilities = result.get("capabilities")
        if not isinstance(result_capabilities, list):
            result_capabilities = capabilities
        candidates.append({
            "group_id": group_id,
            "role_id": role_id,
            "role_label": _role_label(config, role_id),
            "model": result.get("model"),
            "executor": result.get("executor"),
            "matched": matched,
            "available": available,
            "effective_capabilities": list(result_capabilities),
            "reasons": reasons,
        })

    summary_fields = {
        "required_capabilities": list(requirements.get("required_capabilities") or []),
        "allowed_roles": list(requirements.get("allowed_roles") or []),
        "allowed_models": list(requirements.get("allowed_models") or []),
        "allowed_executors": list(requirements.get("allowed_executors") or []),
        "max_claims": requirements.get("max_claims"),
    }

    if evaluation_error:
        reasons = []
        if evaluator.runtime_error is not None:
            reasons.append({
                "code": "runtime_unavailable",
                "params": {"error": evaluator.runtime_error.get("code") or "runtime_unavailable"},
            })
        for group_id, error in sorted(evaluator.resolve_errors.items()):
            reasons.append({
                "code": "resolve_failed",
                "params": {"group": group_id, "error": error},
            })
        for candidate in candidates:
            for reason in candidate.get("reasons", ()):
                if reason.get("code") == "eligibility_error":
                    reasons.append(reason)
        reasons = _dedupe_reasons(reasons) or [{"code": "evaluation_failed", "params": {}}]
        return {
            "status": "unknown",
            "eligible_count": None,
            "available_count": None,
            **summary_fields,
            "reasons": reasons,
            "candidates": candidates,
        }

    matched_candidates = [c for c in candidates if c["matched"]]
    eligible_count = len(matched_candidates)
    available_count = sum(1 for c in matched_candidates if c["available"])
    if eligible_count == 0:
        status = "none"
        reasons = _dedupe_reasons(
            [reason for candidate in candidates for reason in candidate["reasons"]]
        )
        if not reasons:
            reasons = [{"code": "no_eligible_group", "params": {}}]
    elif available_count == 0:
        status = "busy"
        groups = [c["group_id"] for c in matched_candidates]
        if passive_claim:
            resident_groups = []
            claim_capacity_groups = []
            for candidate in matched_candidates:
                group = evaluator.groups.get(candidate["group_id"])
                if isinstance(group, dict) and "count" in group:
                    resident_groups.append(candidate["group_id"])
                else:
                    claim_capacity_groups.append(candidate["group_id"])
            reasons = []
            if resident_groups:
                reasons.append({
                    "code": "no_idle_resident_instance",
                    "params": {"groups": resident_groups},
                })
            if claim_capacity_groups:
                reasons.append({
                    "code": "no_claim_capacity",
                    "params": {"groups": claim_capacity_groups},
                })
            if not reasons:
                reasons = [{
                    "code": "no_idle_resident_instance",
                    "params": {"groups": groups},
                }]
        else:
            reasons = [{
                "code": "capacity_exhausted",
                "params": {"groups": groups},
            }]
    else:
        status = "available"
        reasons = []

    return {
        "status": status,
        "eligible_count": eligible_count,
        "available_count": available_count,
        **summary_fields,
        "reasons": reasons,
        "candidates": candidates,
    }


def _eligibility_summary(evaluation):
    return {
        "status": evaluation["status"],
        "eligible_count": evaluation["eligible_count"],
        "available_count": evaluation["available_count"],
        "required_capabilities": list(evaluation["required_capabilities"]),
        "allowed_roles": list(evaluation["allowed_roles"]),
        "allowed_models": list(evaluation["allowed_models"]),
        "allowed_executors": list(evaluation["allowed_executors"]),
        "max_claims": evaluation.get("max_claims"),
        "reasons": copy.deepcopy(evaluation["reasons"]),
    }


def _invalid_eligibility(error):
    params = {}
    details = error.get("details")
    if isinstance(details, dict):
        params.update(copy.deepcopy(details))
    message = error.get("message")
    if isinstance(message, str) and message:
        params.setdefault("message", message)
    return {
        "status": "unknown",
        "eligible_count": None,
        "available_count": None,
        "required_capabilities": [],
        "allowed_roles": [],
        "allowed_models": [],
        "allowed_executors": [],
        "max_claims": None,
        "reasons": [{"code": "invalid_task_requirements", "params": params}],
    }


def _claims_present(claims):
    """Return whether a task-scoped claim list contains any claim row."""
    if isinstance(claims, Mapping):
        values = list(claims.values())
    else:
        values = list(claims or ())
    for value in values:
        if (
            isinstance(value, (list, tuple))
            and len(value) == 2
            and isinstance(value[1], dict)
        ):
            value = value[1]
        if isinstance(value, dict):
            return True
    return False


def _dispatch_claim_state(
    dispatch_mode,
    requirements_valid,
    claims,
    eligibility_status,
    max_claims=None,
):
    if not requirements_valid:
        # Invalid requirements degrade eligibility to unknown; never imply the
        # task is claimable or definitively unclaimable.
        return "unknown"
    if dispatch_mode != "passive_claim":
        return None
    if max_claims is not None and max_claims <= 0:
        return "unavailable"
    if _claims_present(claims):
        return "claimed"
    if eligibility_status == "available":
        return "claimable"
    if eligibility_status == "unknown":
        return "unknown"
    return "unavailable"


def _has_open_seat(events):
    """Whether any current trigger occurrence still has an unclaimed open seat."""
    for event in events or ():
        if not isinstance(event, dict) or event.get("superseded") or event.get("resolution"):
            continue
        closed = event.get("closed") if isinstance(event.get("closed"), dict) else {}
        results = event.get("results") if isinstance(event.get("results"), dict) else {}
        roles = event.get("roles") if isinstance(event.get("roles"), dict) else {}
        for role_id, count in roles.items():
            if not isinstance(role_id, str) or isinstance(count, bool) or not isinstance(count, int):
                continue
            for index in range(max(0, count)):
                label = slot_label(role_id, index)
                if label not in closed and label not in results:
                    return True
    return False


# ---------------------------------------------------------------------------
# Task view construction


def _extract_title_summary(material, record_id, record):
    domain = record.get("domain") if isinstance(record.get("domain"), dict) else {}
    candidates = [domain.get(field) for field in _TITLE_DOMAIN_FIELDS]
    candidates.append(record.get("body"))
    candidates.append(domain.get("content"))
    for value in candidates:
        if not isinstance(value, str):
            continue
        text = " ".join(value.split())
        if text:
            return text[:240], text[:300], "field"
    return f"{material} · {record_id}", None, "fallback"


def _event_rule(config, event):
    raw = getattr(config, "raw", None)
    triggers = raw.get("triggers") if isinstance(raw, dict) else None
    if not isinstance(triggers, dict):
        return None
    rule = triggers.get(event.get("trigger_id"))
    return rule if isinstance(rule, dict) else None


def _task_trigger_roles(config, events):
    roles = set()
    for event in events:
        event_roles = event.get("roles") if isinstance(event.get("roles"), dict) else None
        if event_roles:
            roles.update(
                role for role in event_roles if isinstance(role, str) and role
            )
            continue
        rule = _event_rule(config, event)
        rule_roles = rule.get("roles") if isinstance(rule, dict) else None
        if isinstance(rule_roles, dict):
            roles.update(
                role for role in rule_roles if isinstance(role, str) and role
            )
    return sorted(roles)


def _assignments_count(events):
    current = [event for event in events if not event.get("superseded")]
    selected = current if current else (
        sorted(events, key=_event_sort_key)[-1:] if events else []
    )
    total = 0
    for event in selected:
        roles = event.get("roles") if isinstance(event.get("roles"), dict) else {}
        for count in roles.values():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                total += count
    return total


def _active_executions_count(executions, instances, local_executions):
    active_ids = set()
    for execution_id, execution in executions or ():
        if not isinstance(execution_id, str) or not isinstance(execution, dict):
            continue
        if not execution.get("finished") and not execution.get("fenced"):
            active_ids.add(execution_id)
    for instance in instances or ():
        if not isinstance(instance, dict) or instance.get("status") == "closed":
            continue
        execution_id = instance.get("current_execution")
        if isinstance(execution_id, str) and execution_id:
            active_ids.add(execution_id)
    for execution_id, local in (local_executions or {}).items():
        if not isinstance(execution_id, str) or not isinstance(local, dict):
            continue
        if local.get("status") in _ACTIVE_INSTANCE_STATES:
            active_ids.add(execution_id)
    return len(active_ids)


def _build_task_view(
    *,
    config,
    material,
    record_id,
    raw_record,
    visible_record,
    events,
    claims,
    executions,
    instances,
    local_executions,
    driver_blocks,
    evaluator,
    include_candidates,
):
    try:
        requirements = requirements_from_record(visible_record)
        invalid_requirements = None
    except ResearchError as exc:
        requirements = None
        invalid_requirements = {
            "code": exc.code,
            "message": exc.message,
            "details": exc.details,
        }

    title, summary, title_source = _extract_title_summary(
        material, record_id, visible_record
    )

    current_events = [event for event in events if not event.get("superseded")]
    relevant_events = current_events or events
    is_review = any(
        (rule := _event_rule(config, event)) is not None and "result" in rule
        for event in relevant_events
    )
    kind = "review" if is_review else "task"

    rule_ids = sorted({
        event.get("trigger_id")
        for event in events
        if isinstance(event.get("trigger_id"), str) and event.get("trigger_id")
    })

    status_analysis = normalize_status(
        visible_record,
        events,
        claims={key: claim for key, claim in claims if isinstance(key, str)},
        executions={eid: execution for eid, execution in executions},
        instances=instances,
        local_executions=local_executions,
        driver_blocks=driver_blocks,
        source={"material": material, "id": record_id},
    )

    if requirements is None:
        eligibility = _invalid_eligibility(invalid_requirements)
        if include_candidates:
            eligibility["candidates"] = []
    else:
        trigger_roles = _task_trigger_roles(config, events)
        evaluation = _evaluate_eligibility(config, requirements, trigger_roles, evaluator)
        eligibility = evaluation if include_candidates else _eligibility_summary(evaluation)

    role_ids = set()
    for event in relevant_events:
        event_roles = event.get("roles") if isinstance(event.get("roles"), dict) else {}
        role_ids.update(
            role for role in event_roles if isinstance(role, str) and role
        )
    roles = [
        {"id": role_id, "label": _role_label(config, role_id)}
        for role_id in sorted(role_ids)
    ]

    dispatch_mode = requirements["dispatch_mode"] if requirements is not None else "unknown"
    claim_state = _dispatch_claim_state(
        dispatch_mode,
        requirements is not None,
        claims,
        eligibility.get("status"),
        max_claims=(
            requirements.get("max_claims") if requirements is not None else None
        ),
    )
    if claim_state == "claimable" and (
        status_analysis["normalized"] in {"completed", "cancelled"}
        or not _has_open_seat(events)
    ):
        claim_state = "unavailable"
    view = {
        "task_id": encode_task_id(material, record_id),
        "title": title,
        "title_source": title_source,
        "summary": summary,
        "kind": kind,
        "kind_label": _KIND_LABELS[kind],
        "source": {
            "material": material,
            "record_id": record_id,
            "rule_ids": rule_ids,
        },
        "normalized_status": status_analysis["normalized"],
        "outcome": status_analysis["outcome"],
        "status_reason_code": status_analysis["reason_code"],
        "status_reason_params": status_analysis["reason_params"],
        "raw_status": visible_record.get("status"),
        "record_state": visible_record.get("record_state"),
        "created_at": visible_record.get("created_at"),
        "updated_at": visible_record.get("updated_at"),
        "revision": raw_record.get("_revision"),
        "roles": roles,
        "dispatch": {"mode": dispatch_mode, "claim_state": claim_state},
        "eligibility": eligibility,
        "occurrences_count": len(events),
        "assignments_count": _assignments_count(events),
        "active_executions": _active_executions_count(
            executions, instances, local_executions
        ),
        "actions": [],
    }
    return view, status_analysis


# ---------------------------------------------------------------------------
# Permission, control and local projections


def _is_operator(principal):
    if principal is None:
        return False
    # Production operators are user principals with admin=True; existing test
    # fixtures also construct kind="operator" with admin=True.
    return bool(
        getattr(principal, "admin", False) is True
        and getattr(principal, "kind", None) in {"user", "operator"}
    )


def _read_view(state):
    store = getattr(state, "store", None)
    if store is not None and hasattr(store, "read_view"):
        return store.read_view()
    return nullcontext()


def _iter_events(control):
    events = control.get("trigger_events") if isinstance(control, dict) else None
    if events is None:
        return
    items = events.items() if hasattr(events, "items") else ()
    for key, event in items:
        if not isinstance(event, dict):
            continue
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id:
            event_id = key if isinstance(key, str) else ""
        if not event_id:
            continue
        ref = _source_tuple(event.get("source"))
        if ref is None:
            continue
        if event.get("id") != event_id:
            event = {**event, "id": event_id}
        yield event_id, ref, event


def _collection_items(control, name):
    values = control.get(name) if isinstance(control, dict) else None
    if values is None:
        return []
    if hasattr(values, "items"):
        return list(values.items())
    if isinstance(values, dict):
        return list(values.items())
    return []


def _source_context(state, operator, acl, material, record_id):
    states = getattr(state.config, "states", None)
    schema = states.get(material) if isinstance(states, dict) else None
    if not isinstance(schema, dict):
        return None
    if schema.get("scope", "shared") != "shared":
        return None
    raw_record = state.store.get_record(material, record_id, "shared")
    if not isinstance(raw_record, dict):
        return None
    if (
        raw_record.get("record_type") == "board_internal"
        or raw_record.get("board_removed")
        or raw_record.get("board_anchor")
    ):
        return None
    if operator:
        return raw_record, raw_record
    try:
        visible = acl.read(material, raw_record)
    except ResearchError as exc:
        if exc.code in {"permission_denied", "not_found_or_not_visible"}:
            return None
        raise
    if not isinstance(visible, dict) or not visible:
        return None
    return raw_record, visible


def _driver_blocked_ids(store, instance_ids):
    ids = sorted({
        instance_id for instance_id in instance_ids
        if isinstance(instance_id, str) and instance_id
    })
    if not ids:
        return set()
    db = getattr(store, "db", None)
    if db is None:
        return set()
    lock = getattr(store, "lock", None)
    context = lock if lock is not None else nullcontext()
    blocked = set()
    with context:
        for start in range(0, len(ids), 400):
            batch = ids[start : start + 400]
            marks = ",".join("?" for _ in batch)
            try:
                rows = db.execute(
                    f"SELECT key FROM local WHERE namespace='driver_blocks' "
                    f"AND key IN ({marks})",
                    tuple(batch),
                ).fetchall()
            except Exception:
                return blocked
            for row in rows:
                if isinstance(row[0], str):
                    blocked.add(row[0])
    return blocked


def _add_local_execution_row(rows, row):
    if len(row) < 12:
        return
    execution_id = row[0]
    if not isinstance(execution_id, str):
        return
    values = list(row[1:12])
    rows[execution_id] = {
        "execution_id": execution_id,
        "status": values[0],
        "instance_id": values[1],
        "role_id": values[2],
        "started_at": values[3],
        "usage_tokens": values[4],
        "usage_seconds": values[5],
        "accounting_pending": values[6],
        "trigger_event_id": values[7],
        "trigger_index": values[8],
        "task_ref_material": values[9],
        "task_ref_id": values[10],
    }


def _local_execution_rows(store, shared_ids, material, record_id):
    """Project only whitelisted local execution fields with json_extract."""
    db = getattr(store, "db", None)
    if db is None:
        return {}
    lock = getattr(store, "lock", None)
    context = lock if lock is not None else nullcontext()
    rows = {}
    with context:
        try:
            cursor = db.execute(
                _LOCAL_EXEC_QUERY
                + "AND json_extract(value,'$.spec.task_ref.material')=? "
                  "AND json_extract(value,'$.spec.task_ref.id')=?",
                (material, record_id),
            )
            for row in cursor.fetchall():
                _add_local_execution_row(rows, row)
        except Exception:
            return rows
        missing = [
            execution_id for execution_id in shared_ids
            if isinstance(execution_id, str) and execution_id not in rows
        ]
        for start in range(0, len(missing), 400):
            batch = missing[start : start + 400]
            marks = ",".join("?" for _ in batch)
            try:
                cursor = db.execute(
                    _LOCAL_EXEC_QUERY + f"AND key IN ({marks})", tuple(batch)
                )
                for row in cursor.fetchall():
                    _add_local_execution_row(rows, row)
            except Exception:
                continue
    return rows


def _build_execution_summaries(task_executions, local_by_eid):
    shared = {}
    for execution_id, execution in task_executions:
        if isinstance(execution_id, str) and isinstance(execution, dict):
            shared[execution_id] = execution
    all_ids = set(shared)
    all_ids.update(
        execution_id for execution_id in local_by_eid if isinstance(execution_id, str)
    )
    summaries = []
    for execution_id in all_ids:
        execution = shared.get(execution_id)
        local = local_by_eid.get(execution_id)
        local_status = local.get("status") if isinstance(local, dict) else None
        if not isinstance(local_status, str) or not local_status.strip():
            local_status = None
        if execution is not None:
            if execution.get("finished"):
                shared_state = "finished"
            elif execution.get("fenced"):
                shared_state = "fenced"
            else:
                shared_state = "active"
        else:
            shared_state = None
        state = local_status or shared_state or "unknown"
        shared_usage = (
            execution.get("usage")
            if isinstance(execution, dict) and isinstance(execution.get("usage"), dict)
            else {}
        )
        usage_tokens = (
            local.get("usage_tokens")
            if isinstance(local, dict) and local.get("usage_tokens") is not None
            else shared_usage.get("tokens")
        )
        usage_seconds = (
            local.get("usage_seconds")
            if isinstance(local, dict) and local.get("usage_seconds") is not None
            else shared_usage.get("execution_seconds")
        )
        if isinstance(local, dict):
            # The local execution owns the settlement flag once it exists;
            # an absent key means settlement has not entered a pending state.
            accounting_pending = bool(local.get("accounting_pending", False))
        elif isinstance(execution, dict):
            accounting_pending = bool(execution.get("usage_pending", False))
        else:
            accounting_pending = False
        summaries.append({
            "execution_id": execution_id,
            "instance_id": (
                (local.get("instance_id") if isinstance(local, dict) else None)
                or (execution.get("instance_id") if execution else None)
            ),
            "role_id": (
                (local.get("role_id") if isinstance(local, dict) else None)
                or (execution.get("role_id") if execution else None)
            ),
            "state": state,
            "shared_finished": bool(execution.get("finished", False)) if execution else False,
            "shared_fenced": bool(execution.get("fenced", False)) if execution else False,
            "started_at": local.get("started_at") if isinstance(local, dict) else None,
            "usage_tokens": usage_tokens,
            "usage_seconds": usage_seconds,
            "accounting_pending": accounting_pending,
        })
    summaries.sort(
        key=lambda row: (str(row.get("started_at") or ""), row["execution_id"]),
        reverse=True,
    )
    return summaries


def _build_occurrences(
    config,
    events,
    task_claims,
    task_executions,
    local_by_eid,
    seat_states,
):
    all_seats = {}
    seat_keys = set()
    for event in events:
        for seat in _event_seats(event):
            all_seats[seat["task_key"]] = seat
            seat_keys.add(seat["task_key"])

    seat_executions = {}
    for execution_id, execution in task_executions:
        if not isinstance(execution_id, str) or not isinstance(execution, dict):
            continue
        key = execution.get("task_key")
        if key not in seat_keys:
            trigger = execution.get("trigger") if isinstance(execution.get("trigger"), dict) else {}
            event_id = trigger.get("event_id")
            index = trigger.get("index")
            role_id = execution.get("role_id")
            if (
                isinstance(event_id, str)
                and isinstance(role_id, str)
                and isinstance(index, int)
                and not isinstance(index, bool)
            ):
                derived = slot_key(event_id, role_id, index)
                key = derived if derived in seat_keys else None
            else:
                key = None
        if key in seat_keys:
            seat_executions.setdefault(key, set()).add(execution_id)
    for execution_id, local in local_by_eid.items():
        if not isinstance(execution_id, str) or not isinstance(local, dict):
            continue
        key = _local_seat_key(local)
        if key in seat_keys:
            seat_executions.setdefault(key, set()).add(execution_id)

    claims_by_key = {
        key: claim for key, claim in task_claims
        if isinstance(key, str) and isinstance(claim, dict)
    }
    claims_by_trigger = {}
    for key, claim in task_claims:
        if not isinstance(claim, dict):
            continue
        trigger = claim.get("trigger") if isinstance(claim.get("trigger"), dict) else {}
        event_id = trigger.get("event_id")
        index = trigger.get("index")
        role_id = claim.get("role_id")
        if (
            isinstance(event_id, str)
            and isinstance(role_id, str)
            and isinstance(index, int)
            and not isinstance(index, bool)
        ):
            claims_by_trigger[slot_key(event_id, role_id, index)] = claim

    occurrences = []
    for event in sorted(events, key=_event_sort_key):
        event_id = event.get("id")
        roles = event.get("roles") if isinstance(event.get("roles"), dict) else {}
        closed = event.get("closed") if isinstance(event.get("closed"), dict) else {}
        results = event.get("results") if isinstance(event.get("results"), dict) else {}
        seats = []
        for seat in _event_seats(event):
            key = seat["task_key"]
            claim = claims_by_key.get(key) or claims_by_trigger.get(key)
            claim_view = None
            if isinstance(claim, dict):
                claim_view = {
                    field: claim.get(field)
                    for field in ("instance_id", "node_id", "role_id", "claim_id")
                }
            result = results.get(seat["label"])
            if result is None and event.get("resolution") is not None:
                result = event.get("resolution")
            state = seat_states.get(key, "unknown")
            if state not in NORMALIZED_STATES:
                state = "unknown"
            seats.append({
                "task_key": key,
                "label": seat["label"],
                "role_id": seat["role_id"],
                "role_label": _role_label(config, seat["role_id"]),
                "index": seat["index"],
                "state": state,
                "claim": claim_view,
                "closed": seat["label"] in closed,
                "result": copy.deepcopy(result) if result is not None else None,
                "execution_ids": sorted(seat_executions.get(key, ())),
            })
        occurrences.append({
            "occurrence_id": event_id,
            "rule_id": event.get("trigger_id"),
            "superseded": bool(event.get("superseded")),
            "source_revision": event.get("source_revision"),
            "source_state": event.get("source_state"),
            "roles": copy.deepcopy(dict(roles)),
            "seats": seats,
            "resolution": (
                copy.deepcopy(event.get("resolution"))
                if event.get("resolution") is not None
                else None
            ),
        })
    return occurrences


def _sanitize_public_value(value):
    if isinstance(value, dict):
        return {
            key: _sanitize_public_value(item)
            for key, item in value.items()
            if isinstance(key, str) and not key.startswith("_")
        }
    if isinstance(value, list):
        return [_sanitize_public_value(item) for item in value]
    return copy.deepcopy(value)


def _detail_fields(config, material, visible_record):
    domain = visible_record.get("domain")
    domain = domain if isinstance(domain, dict) else {}
    states = getattr(config, "states", None)
    schema = states.get(material) if isinstance(states, dict) else None
    definitions = (
        schema.get("domain_fields")
        if isinstance(schema, dict) and isinstance(schema.get("domain_fields"), dict)
        else {}
    )
    ordered = [
        key for key in definitions
        if isinstance(key, str) and key in domain and not key.startswith("_")
    ]
    ordered.extend(sorted(
        key for key in domain
        if isinstance(key, str) and key not in definitions and not key.startswith("_")
    ))
    fields = []
    for key in ordered:
        if len(fields) >= _MAX_FIELDS:
            break
        definition = definitions.get(key)
        definition = definition if isinstance(definition, dict) else {}
        label = definition.get("description")
        if not isinstance(label, str) or not label.strip():
            label = key
        fields.append({
            "key": key,
            "label": label,
            "value": _sanitize_public_value(domain[key]),
        })
    return fields


def _conversation_instance_id(runtime, task_instances, local_by_eid, material, record_id, event_ids):
    def pick(rows):
        scored = []
        for instance in rows:
            if not isinstance(instance, dict):
                continue
            instance_id = instance.get("instance_id")
            if not isinstance(instance_id, str) or not instance_id:
                continue
            alive = 1 if instance.get("status") != "closed" else 0
            scored.append((
                alive,
                str(instance.get("created_at") or ""),
                instance_id,
            ))
        return max(scored)[2] if scored else None

    found = pick(task_instances or ())
    if found:
        return found
    if runtime is not None and hasattr(runtime, "list_instances"):
        try:
            history = runtime.list_instances(include_history=True)
        except Exception:
            history = None
        if history:
            target = (material, record_id)
            matched = []
            for instance in history:
                if not isinstance(instance, dict):
                    continue
                ref = _source_tuple(instance.get("task_ref"))
                trigger = instance.get("trigger") if isinstance(instance.get("trigger"), dict) else {}
                if ref == target or trigger.get("event_id") in event_ids:
                    matched.append(instance)
            found = pick(matched)
            if found:
                return found
    candidates = []
    for execution_id, local in (local_by_eid or {}).items():
        if not isinstance(local, dict):
            continue
        instance_id = local.get("instance_id")
        if isinstance(instance_id, str) and instance_id:
            candidates.append((
                str(local.get("started_at") or ""),
                str(execution_id),
                instance_id,
            ))
    if candidates:
        return max(candidates)[2]
    return None


def _detail_actions(
    *,
    runtime,
    config,
    operator,
    material,
    record_id,
    schema,
    task_instances,
    local_by_eid,
    event_ids,
):
    web_visible = bool(schema.get("show_in_web", True)) and schema.get("scope", "shared") == "shared"
    actions = [{
        "id": "open_source_record",
        "decision": "allowed" if web_visible else "denied",
        "denied_reason_code": None if web_visible else "not_visible",
        "target": {"material": material, "record_id": record_id},
    }]
    instance_id = _conversation_instance_id(
        runtime, task_instances, local_by_eid, material, record_id, event_ids
    )
    if instance_id:
        actions.append({
            "id": "open_conversation",
            "decision": "allowed" if operator else "denied",
            "denied_reason_code": None if operator else "management_required",
            "target": {"instance_id": instance_id},
        })
    return actions


# ---------------------------------------------------------------------------
# Filters, sorting and cursor


def _clean_filter(value, *, lower=False):
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value:
        return None
    return value.lower() if lower else value


def _normalize_filters(status, kind, role, dispatch_mode, eligibility, q):
    return {
        "status": _clean_filter(status, lower=True),
        "kind": _clean_filter(kind, lower=True),
        "role": _clean_filter(role),
        "dispatch_mode": _clean_filter(dispatch_mode, lower=True),
        "eligibility": _clean_filter(eligibility, lower=True),
        "q": _clean_filter(q, lower=True) or "",
    }


def _task_haystack(view):
    parts = [view.get("title") or "", view.get("summary") or ""]
    for role in view.get("roles") or ():
        if isinstance(role, dict) and isinstance(role.get("label"), str):
            parts.append(role["label"])
    eligibility = view.get("eligibility")
    if isinstance(eligibility, dict):
        for capability in eligibility.get("required_capabilities") or ():
            if isinstance(capability, str):
                parts.append(capability)
    return "\n".join(parts).lower()


def _matches_filters(view, filters, *, include_status=True):
    if include_status and filters["status"] is not None:
        if view.get("normalized_status") != filters["status"]:
            return False
    if filters["kind"] is not None and view.get("kind") != filters["kind"]:
        return False
    if filters["role"] is not None:
        if not any(
            isinstance(role, dict) and role.get("id") == filters["role"]
            for role in view.get("roles") or ()
        ):
            return False
    if filters["dispatch_mode"] is not None:
        dispatch = view.get("dispatch") if isinstance(view.get("dispatch"), dict) else {}
        if dispatch.get("mode") != filters["dispatch_mode"]:
            return False
    if filters["eligibility"] is not None:
        eligibility = view.get("eligibility") if isinstance(view.get("eligibility"), dict) else {}
        if eligibility.get("status") != filters["eligibility"]:
            return False
    term = filters["q"]
    if term and term not in _task_haystack(view):
        return False
    return True


def _sort_key(view):
    timestamp = view.get("updated_at") or view.get("created_at") or ""
    if not isinstance(timestamp, str):
        timestamp = ""
    return timestamp, str(view.get("task_id") or "")


def _clamp_limit(limit):
    if limit is None or isinstance(limit, bool):
        return _DEFAULT_LIMIT
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return _DEFAULT_LIMIT
    return max(1, min(_MAX_LIMIT, value))


def _cursor_digest(filters, after):
    return digest([
        "task_center_cursor",
        _CURSOR_VERSION,
        _CURSOR_SORT,
        filters,
        after[0],
        after[1],
    ])


def _encode_cursor(filters, after):
    payload = {
        "v": _CURSOR_VERSION,
        "s": _CURSOR_SORT,
        "f": filters,
        "a": [after[0], after[1]],
        "g": _cursor_digest(filters, after),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")


def _invalid_cursor():
    return ResearchError("invalid_cursor", "Invalid task center cursor")


def _decode_cursor(cursor, filters):
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
        raise _invalid_cursor()
    core = cursor.rstrip("=")
    allowed = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    if not core or any(character not in allowed for character in core):
        raise _invalid_cursor()
    padded = core + "=" * (-len(core) % 4)
    try:
        decoded = base64.b64decode(
            padded.encode("ascii"), altchars=b"-_", validate=True
        )
        payload = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError):
        raise _invalid_cursor() from None
    if not isinstance(payload, dict) or payload.get("v") != _CURSOR_VERSION:
        raise _invalid_cursor()
    if payload.get("s") != _CURSOR_SORT:
        raise _invalid_cursor()
    if payload.get("f") != filters:
        raise _invalid_cursor()
    after = payload.get("a")
    if (
        not isinstance(after, list)
        or len(after) != 2
        or not all(isinstance(part, str) for part in after)
    ):
        raise _invalid_cursor()
    if payload.get("g") != _cursor_digest(filters, after):
        raise _invalid_cursor()
    return after[0], after[1]


def _build_facets(config, views):
    present_kinds = {view.get("kind") for view in views}
    kinds = [
        {"id": kind, "label": _KIND_LABELS[kind]}
        for kind in _KIND_ORDER
        if kind in present_kinds
    ]
    role_ids = set()
    for view in views:
        for role in view.get("roles") or ():
            if isinstance(role, dict) and isinstance(role.get("id"), str):
                role_ids.add(role["id"])
    roles = [
        {"id": role_id, "label": _role_label(config, role_id)}
        for role_id in sorted(role_ids)
    ]
    present_modes = {
        view.get("dispatch", {}).get("mode")
        for view in views
        if isinstance(view.get("dispatch"), dict)
    }
    dispatch_modes = [
        {"id": mode, "label": _DISPATCH_LABELS[mode]}
        for mode in DISPATCH_MODES
        if mode in present_modes
    ]
    return {
        "kinds": kinds,
        "roles": roles,
        "dispatch_modes": dispatch_modes,
    }


# ---------------------------------------------------------------------------
# Public read models


def task_center_page(
    state,
    runtime,
    *,
    principal,
    status=None,
    kind=None,
    role=None,
    dispatch_mode=None,
    eligibility=None,
    q="",
    cursor=None,
    limit=30,
):
    """Return one permission-filtered page of task center views."""
    config = state.config
    operator = _is_operator(principal)
    filters = _normalize_filters(status, kind, role, dispatch_mode, eligibility, q)
    cursor_key = _decode_cursor(cursor, filters) if cursor is not None else None

    with _read_view(state):
        acl = None if operator else state._guard(principal)
        control = state._control()

        grouped = {}
        for event_id, ref, event in _iter_events(control):
            grouped.setdefault(ref, []).append(event)

        visible_sources = []
        for material, record_id in sorted(grouped):
            context = _source_context(state, operator, acl, material, record_id)
            if context is None:
                continue
            raw_record, visible_record = context
            visible_sources.append((
                material, record_id, raw_record, visible_record, grouped[(material, record_id)]
            ))

        instances, runtime_error = _load_instances(runtime)

        events_id_to_task = {}
        slot_key_to_task = {}
        for material, record_id, _raw, _visible, events in visible_sources:
            ref = (material, record_id)
            for event in events:
                event_id = event.get("id")
                if isinstance(event_id, str) and event_id:
                    events_id_to_task[event_id] = ref
                for seat in _event_seats(event):
                    slot_key_to_task[seat["task_key"]] = ref

        visible_sources_set = {(m, r) for m, r, _raw, _vis, _ev in visible_sources}
        task_instances = {ref: [] for ref in visible_sources_set}
        for instance in instances:
            target = _source_tuple(instance.get("task_ref"))
            if target not in task_instances:
                trigger = instance.get("trigger") if isinstance(instance.get("trigger"), dict) else {}
                target = events_id_to_task.get(trigger.get("event_id"))
            if target in task_instances:
                task_instances[target].append(instance)

        blocked_ids = _driver_blocked_ids(
            state.store,
            {
                instance.get("instance_id")
                for rows in task_instances.values()
                for instance in rows
                if instance.get("status") != "closed"
            },
        )

        claims_by_task = {ref: [] for ref in visible_sources_set}
        for key, claim in _collection_items(control, "claims"):
            if not isinstance(key, str) or not isinstance(claim, dict):
                continue
            target = None
            if key in slot_key_to_task:
                target = slot_key_to_task[key]
            if target is None:
                ref = _source_tuple(claim.get("task_ref"))
                if ref in visible_sources_set:
                    target = ref
            if target is None:
                trigger = claim.get("trigger") if isinstance(claim.get("trigger"), dict) else {}
                event_id = trigger.get("event_id")
                if isinstance(event_id, str):
                    target = events_id_to_task.get(event_id)
            if target is None:
                trigger = claim.get("trigger") if isinstance(claim.get("trigger"), dict) else {}
                event_id = trigger.get("event_id")
                index = trigger.get("index")
                role_id = claim.get("role_id")
                if (
                    isinstance(event_id, str)
                    and isinstance(role_id, str)
                    and isinstance(index, int)
                    and not isinstance(index, bool)
                ):
                    target = slot_key_to_task.get(slot_key(event_id, role_id, index))
            if target in claims_by_task:
                claims_by_task[target].append((key, claim))

        executions_by_task = {ref: [] for ref in visible_sources_set}
        for execution_id, execution in _collection_items(control, "executions"):
            if not isinstance(execution_id, str) or not isinstance(execution, dict):
                continue
            target = _source_tuple(execution.get("task_ref"))
            if target not in visible_sources_set:
                task_key = execution.get("task_key")
                target = slot_key_to_task.get(task_key) if isinstance(task_key, str) else None
            if target is None:
                trigger = execution.get("trigger") if isinstance(execution.get("trigger"), dict) else {}
                event_id = trigger.get("event_id")
                if isinstance(event_id, str):
                    target = events_id_to_task.get(event_id)
            if target is None:
                trigger = execution.get("trigger") if isinstance(execution.get("trigger"), dict) else {}
                event_id = trigger.get("event_id")
                index = trigger.get("index")
                role_id = execution.get("role_id")
                if (
                    isinstance(event_id, str)
                    and isinstance(role_id, str)
                    and isinstance(index, int)
                    and not isinstance(index, bool)
                ):
                    target = slot_key_to_task.get(slot_key(event_id, role_id, index))
            if target in executions_by_task:
                executions_by_task[target].append((execution_id, execution))

        evaluator = _GroupEvaluator(config, instances, runtime_error=runtime_error)
        views = []
        for material, record_id, raw_record, visible_record, events in visible_sources:
            ref = (material, record_id)
            view, _analysis = _build_task_view(
                config=config,
                material=material,
                record_id=record_id,
                raw_record=raw_record,
                visible_record=visible_record,
                events=events,
                claims=claims_by_task.get(ref, []),
                executions=executions_by_task.get(ref, []),
                instances=task_instances.get(ref, []),
                local_executions=None,
                driver_blocks=blocked_ids,
                evaluator=evaluator,
                include_candidates=False,
            )
            views.append(view)

    base = [view for view in views if _matches_filters(view, filters, include_status=False)]
    by_status = {state_name: 0 for state_name in NORMALIZED_STATES}
    for view in base:
        status_name = view.get("normalized_status")
        if status_name in by_status:
            by_status[status_name] += 1
    summary = {"total": len(base), "by_status": by_status}

    filtered = [
        view for view in base
        if _matches_filters(view, filters, include_status=True)
    ]
    ordered = sorted(filtered, key=_sort_key, reverse=True)
    if cursor_key is not None:
        ordered = [view for view in ordered if _sort_key(view) < cursor_key]
    page_limit = _clamp_limit(limit)
    items = ordered[:page_limit]
    next_cursor = (
        _encode_cursor(filters, _sort_key(items[-1]))
        if len(ordered) > page_limit and items
        else None
    )
    return {
        "items": items,
        "next_cursor": next_cursor,
        "summary": summary,
        "facets": _build_facets(config, views),
        "generated_at": utc_now(),
    }


def _events_for_source(control, material, record_id):
    events = []
    for _event_id, ref, event in _iter_events(control):
        if ref == (material, record_id):
            events.append(event)
    events.sort(key=_event_sort_key)
    return events


def _task_control_entries(control, material, record_id, events):
    seat_keys = {
        seat["task_key"]
        for event in events
        for seat in _event_seats(event)
    }
    event_ids = {
        event.get("id") for event in events if isinstance(event.get("id"), str)
    }
    target = (material, record_id)
    claims = []
    for key, claim in _collection_items(control, "claims"):
        if not isinstance(key, str) or not isinstance(claim, dict):
            continue
        trigger = claim.get("trigger") if isinstance(claim.get("trigger"), dict) else {}
        if (
            key in seat_keys
            or _source_tuple(claim.get("task_ref")) == target
            or trigger.get("event_id") in event_ids
        ):
            claims.append((key, claim))
    executions = []
    for execution_id, execution in _collection_items(control, "executions"):
        if not isinstance(execution_id, str) or not isinstance(execution, dict):
            continue
        trigger = execution.get("trigger") if isinstance(execution.get("trigger"), dict) else {}
        if (
            _source_tuple(execution.get("task_ref")) == target
            or execution.get("task_key") in seat_keys
            or trigger.get("event_id") in event_ids
        ):
            executions.append((execution_id, execution))
    return claims, executions


def task_center_detail(state, runtime, *, principal, task_id):
    """Return one permission-filtered task view with read-only detail facets."""
    material, record_id = decode_task_id(task_id)
    config = state.config
    operator = _is_operator(principal)

    with _read_view(state):
        states = getattr(config, "states", None)
        schema = states.get(material) if isinstance(states, dict) else None
        if not isinstance(schema, dict) or schema.get("scope", "shared") != "shared":
            raise ResearchError("not_found_or_not_visible", "Task is absent or not visible")
        control = state._control()
        events = _events_for_source(control, material, record_id)
        if not events:
            raise ResearchError("not_found_or_not_visible", "Task is absent or not visible")
        acl = None if operator else state._guard(principal)
        context = _source_context(state, operator, acl, material, record_id)
        if context is None:
            raise ResearchError("not_found_or_not_visible", "Task is absent or not visible")
        raw_record, visible_record = context

        task_claims, task_executions = _task_control_entries(
            control, material, record_id, events
        )

        instances, runtime_error = _load_instances(runtime)
        target = (material, record_id)
        event_ids = {
            event.get("id") for event in events if isinstance(event.get("id"), str)
        }
        task_instances = []
        for instance in instances:
            ref = _source_tuple(instance.get("task_ref"))
            trigger = instance.get("trigger") if isinstance(instance.get("trigger"), dict) else {}
            if ref == target or trigger.get("event_id") in event_ids:
                task_instances.append(instance)

        blocked_ids = _driver_blocked_ids(
            state.store,
            {
                instance.get("instance_id")
                for instance in task_instances
                if instance.get("status") != "closed"
            },
        )
        local_by_eid = _local_execution_rows(
            state.store,
            [execution_id for execution_id, _execution in task_executions],
            material,
            record_id,
        )

        evaluator = _GroupEvaluator(config, instances, runtime_error=runtime_error)
        view, status_analysis = _build_task_view(
            config=config,
            material=material,
            record_id=record_id,
            raw_record=raw_record,
            visible_record=visible_record,
            events=events,
            claims=task_claims,
            executions=task_executions,
            instances=task_instances,
            local_executions=local_by_eid,
            driver_blocks=blocked_ids,
            evaluator=evaluator,
            include_candidates=True,
        )

        status_basis = {
            "normalized": view["normalized_status"],
            "raw_status": view["raw_status"],
            "record_state": view["record_state"],
            "reason_code": view["status_reason_code"],
            "reason_params": copy.deepcopy(view["status_reason_params"]),
            "as_of": utc_now(),
            "counts_by_status": copy.deepcopy(status_analysis["counts_by_status"]),
        }
        occurrences = _build_occurrences(
            config,
            events,
            task_claims,
            task_executions,
            local_by_eid,
            status_analysis["seat_states"],
        )
        executions = _build_execution_summaries(task_executions, local_by_eid)
        actions = _detail_actions(
            runtime=runtime,
            config=config,
            operator=operator,
            material=material,
            record_id=record_id,
            schema=schema,
            task_instances=task_instances,
            local_by_eid=local_by_eid,
            event_ids=event_ids,
        )

        result = dict(view)
        result.update({
            "fields": _detail_fields(config, material, visible_record),
            "status_basis": status_basis,
            "counts_by_status": copy.deepcopy(status_analysis["counts_by_status"]),
            "occurrences": occurrences,
            "executions": executions,
            "actions": actions,
        })
        return result


def _preview_requirements(requirements):
    if requirements is None:
        requirements = {}
    if not isinstance(requirements, dict):
        raise ResearchError(
            "invalid_task_requirements", "requirements must be an object"
        )
    return requirements_from_record({"domain": requirements})


def eligibility_preview(state, runtime=None, *, requirements):
    """Evaluate form-supplied task requirements against configured groups."""
    normalized = _preview_requirements(requirements)
    config = state.config
    instances, runtime_error = _load_instances(runtime)
    evaluator = _GroupEvaluator(config, instances, runtime_error=runtime_error)
    evaluation = _evaluate_eligibility(config, normalized, None, evaluator)
    return {
        "status": evaluation["status"],
        "eligible_count": evaluation["eligible_count"],
        "available_count": evaluation["available_count"],
        "required_capabilities": list(evaluation["required_capabilities"]),
        "allowed_roles": list(evaluation["allowed_roles"]),
        "allowed_models": list(evaluation["allowed_models"]),
        "allowed_executors": list(evaluation["allowed_executors"]),
        "reasons": copy.deepcopy(evaluation["reasons"]),
        "requirements": dict(normalized),
        "candidates": evaluation["candidates"],
        "evaluated_at": utc_now(),
    }
