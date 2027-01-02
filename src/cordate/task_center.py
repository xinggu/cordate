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
from .state.workflow import spec as workflow_spec, task_definition as workflow_task_definition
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
_TASK_CONTRACT_PROJECTION = "task_contract"
_TASK_CONTRACT_DEFAULT_MATERIAL = "tasks"
_TASK_PRIORITY_ORDER = ("P0", "P1", "P2", "P3")
_TASK_LIFECYCLE_NORMALIZED = {
    "pending": "pending",
    "claimed": "active",
    "active": "active",
    "waiting": "waiting",
    "suspended": "waiting",
    "completed": "completed",
    "failed": "needs_attention",
    "cancelled": "cancelled",
}
_TASK_TERMINAL_LIFECYCLES = frozenset({"completed", "failed", "cancelled"})
_TASK_ROUTE_ACTION_ALIASES = {
    "next": "next_stage",
    "next_stage": "next_stage",
    "advance": "next_stage",
    "continue": "next_stage",
    "return": "return",
    "back": "return",
    "rework": "return",
    "send_back": "return",
    "finish": "finish",
    "complete": "finish",
    "done": "finish",
    "close": "finish",
    "wait": "wait",
    "pause": "wait",
    "hold": "wait",
    "transfer": "transfer",
    "handoff": "transfer",
    "delegate": "transfer",
}

_KIND_LABELS = {"review": "审核任务", "task": "研究任务"}
_KIND_ORDER = ("review", "task")
_DISPATCH_LABELS = {
    "active_trigger": "主动触发",
    "passive_claim": "被动申领",
    "dedicated": "专属派发",
    "assigned": "指定承接",
    "claimed": "认领承接",
}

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
_OPEN_TICKET_STATUSES = frozenset({
    "pending",
    "active",
    "waiting",
    "needs_attention",
})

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


def route_target(value):
    """Return the target kind for a string or ``{task, map}`` route value."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        target = value.get("task")
        if isinstance(target, str):
            return target
    return None


def route_map(value):
    """Return the target-input mapping attached to a workflow route value."""
    if not isinstance(value, dict):
        return {}
    mapping = value.get("map")
    if not isinstance(mapping, dict):
        return {}
    result = {}
    for field, source in mapping.items():
        if not isinstance(field, str) or not field:
            continue
        if not isinstance(source, str) or not source:
            continue
        result[field] = source
    return result


def _workflow_field_schema(fields):
    """Serialize configured input/output fields into a stable list."""
    if not isinstance(fields, dict):
        return []
    schema = []
    for name, definition in fields.items():
        if not isinstance(name, str) or not name or name.startswith("_"):
            continue
        spec = definition if isinstance(definition, dict) else {}
        raw_type = spec.get("type")
        raw_description = spec.get("description")
        raw_enum = spec.get("enum")
        schema.append({
            "name": name,
            "type": raw_type if isinstance(raw_type, str) else None,
            "required": bool(spec.get("required")),
            "description": (
                raw_description if isinstance(raw_description, str) else None
            ),
            "enum": copy.deepcopy(raw_enum) if isinstance(raw_enum, list) else None,
            "pin": bool(spec.get("pin")),
        })
    return schema


def _workflow_routes_and_flat(definition):
    """Return ordered route entries plus the legacy flat outcome -> target map."""
    on_result = definition.get("on_result") if isinstance(definition, dict) else None
    routes = []
    flat = {}
    if not isinstance(on_result, dict):
        return routes, flat
    for outcome, value in on_result.items():
        if not isinstance(outcome, str) or not outcome:
            continue
        target = route_target(value)
        routes.append({
            "outcome": outcome,
            "target": target,
            "map": route_map(value),
        })
        if isinstance(target, str) and target:
            flat[outcome] = target
    return routes, flat


def _workflow_title(definition, ticket_kind):
    title = definition.get("title") if isinstance(definition, dict) else None
    if isinstance(title, str) and title.strip():
        return title
    return ticket_kind


def _workflow_description(definition):
    description = definition.get("description") if isinstance(definition, dict) else None
    return description if isinstance(description, str) else None


def _workflow_outcome_info(raw_status, workflow_task):
    """Map a declared workflow outcome using its ``on_result`` routing."""
    if not isinstance(workflow_task, dict) or not isinstance(raw_status, str):
        return None
    status = raw_status.strip()
    outcomes = workflow_task.get("outcomes") or ()
    if not status or status not in outcomes:
        return None
    on_result = workflow_task.get("on_result")
    on_result = on_result if isinstance(on_result, dict) else {}
    target = route_target(on_result.get(status))
    if target == "finish":
        return {
            "normalized": "completed",
            "outcome": status,
            "reason_code": "workflow_finished",
            "route": "finish",
            "next_kind": None,
        }
    if isinstance(target, str) and target and target not in {"wait", "finish"}:
        return {
            "normalized": "completed",
            "outcome": status,
            "reason_code": "workflow_handed_off",
            "route": "handoff",
            "next_kind": target,
        }
    lowered = status.lower()
    if (
        lowered in _FAILED_STATUSES
        or lowered in _REVISION_OUTCOMES
        or lowered == "rejected"
        or lowered.startswith("rejected_")
    ):
        return {
            "normalized": "needs_attention",
            "outcome": status,
            "reason_code": "workflow_wait",
            "route": "wait",
            "next_kind": None,
        }
    if target != "wait" and lowered in _COMPLETED_OUTCOMES:
        return {
            "normalized": "completed",
            "outcome": _COMPLETED_OUTCOMES[lowered],
            "reason_code": "result_accepted" if _COMPLETED_OUTCOMES[lowered] == "accepted" else "result_done",
            "route": "done",
            "next_kind": None,
        }
    return {
        "normalized": "waiting",
        "outcome": status,
        "reason_code": "workflow_wait",
        "route": "wait",
        "next_kind": None,
    }


def _task_contract_spec(config):
    """Return the normalized new-style tasks contract, or ``None``."""
    raw = getattr(config, "raw", None)
    value = raw.get("tasks") if isinstance(raw, dict) else None
    if not isinstance(value, dict) or not value:
        return None
    return value


def _task_contract_material(config):
    spec = _task_contract_spec(config)
    if spec is None:
        return None
    material = spec.get("material")
    if isinstance(material, str) and material.strip():
        return material.strip()
    if isinstance(spec.get("types"), dict) or any(
        key in spec for key in ("task_types", "tasks", "stages")
    ):
        return _TASK_CONTRACT_DEFAULT_MATERIAL
    return None


def _is_task_contract_material(config, material):
    return bool(
        isinstance(material, str)
        and material
        and _task_contract_material(config) == material
    )


def _contract_text(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _contract_int(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _contract_bool(value):
    return value if isinstance(value, bool) else None


def _contract_types(spec):
    if not isinstance(spec, dict):
        return {}
    raw = spec.get("types")
    if raw is None:
        raw = spec.get("task_types")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        result = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            type_id = item.get("id") or item.get("name") or item.get("type")
            if isinstance(type_id, str) and type_id:
                result[type_id] = item
        return result
    return {}


def _contract_type_definition(spec, type_id):
    if not isinstance(type_id, str) or not type_id:
        return None
    value = _contract_types(spec).get(type_id)
    return value if isinstance(value, dict) else None


def _contract_type_title(definition, type_id):
    if isinstance(definition, dict):
        title = _contract_text(definition.get("title"))
        if title:
            return title
    return _contract_text(type_id) or type_id


def _contract_type_description(definition):
    if not isinstance(definition, dict):
        return None
    return _contract_text(definition.get("description"))


def _contract_initial_stage(definition, stage_entries):
    if isinstance(definition, dict):
        initial = _contract_text(
            definition.get("initial_stage") or definition.get("initial")
        )
        if initial:
            return initial
    return stage_entries[0]["id"] if stage_entries else None


def _contract_field_schema(fields):
    """Serialize a per-stage result or input contract without dropping constraints."""
    schema = []
    if isinstance(fields, dict):
        for name, definition in fields.items():
            if not isinstance(name, str) or not name or name.startswith("_"):
                continue
            item = {}
            if isinstance(definition, dict):
                for key, value in definition.items():
                    if isinstance(key, str) and not key.startswith("_"):
                        item[key] = copy.deepcopy(value)
            elif isinstance(definition, str):
                item["type"] = definition
            item["name"] = name
            schema.append(item)
    elif isinstance(fields, list):
        for definition in fields:
            if isinstance(definition, str):
                name = definition.strip()
                if name:
                    schema.append({"name": name})
                continue
            if not isinstance(definition, dict):
                continue
            name = (
                definition.get("name")
                or definition.get("field")
                or definition.get("id")
                or definition.get("key")
            )
            if not isinstance(name, str) or not name:
                continue
            item = {
                key: copy.deepcopy(value)
                for key, value in definition.items()
                if isinstance(key, str) and not key.startswith("_")
            }
            item["name"] = name
            schema.append(item)
    return schema


def _contract_stage_result_schema(stage_data):
    if not isinstance(stage_data, dict):
        return []
    for key in ("result", "result_schema", "output_schema", "schema"):
        value = stage_data.get(key)
        if isinstance(value, (dict, list)):
            return _contract_field_schema(value)
    return []


def _contract_norm_action(value):
    if not isinstance(value, str):
        return None
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return None
    return _TASK_ROUTE_ACTION_ALIASES.get(key, value.strip())


def _contract_stage_routes(stage_data, stage_id, stage_entries):
    if not isinstance(stage_data, dict):
        return []
    declared = stage_data.get("outcomes")
    if not isinstance(declared, dict):
        declared = stage_data.get("routes")
    if not isinstance(declared, dict):
        return []
    by_id = {entry["id"]: entry for entry in stage_entries}
    current = by_id.get(stage_id)
    current_index = current["index"] if current else None
    routes = []
    for outcome, raw in declared.items():
        if not isinstance(outcome, str) or not outcome:
            continue
        if isinstance(raw, str):
            raw = {"next": raw}
        if not isinstance(raw, dict):
            raw = {}

        action = None
        to_stage = None
        to_outcome = None
        to_type = None
        to_assignee = None
        to_dispatch = None
        label = None

        if isinstance(raw.get("next"), str) and raw["next"].strip():
            target = raw["next"].strip()
            to_stage = target
            target_entry = by_id.get(target)
            if (
                current_index is not None
                and target_entry is not None
                and target_entry["index"] < current_index
            ):
                action = "return"
            else:
                action = "next_stage"
        elif isinstance(raw.get("return"), str) and raw["return"].strip():
            action = "return"
            to_stage = raw["return"].strip()
        elif "complete" in raw and raw.get("complete") not in (None, False, ""):
            action = "finish"
            to_outcome = (
                raw["complete"] if isinstance(raw["complete"], str) else str(raw["complete"])
            )
        elif "wait" in raw and raw.get("wait") not in (None, False, ""):
            action = "wait"
            if isinstance(raw.get("wait"), str) and raw["wait"].strip():
                label = raw["wait"].strip()
        elif "transfer" in raw and raw.get("transfer") not in (None, False, ""):
            action = "transfer"
            transfer = raw.get("transfer")
            if isinstance(transfer, str):
                transfer = {"task_type": transfer}
            if not isinstance(transfer, dict):
                transfer = {}
            to_stage = _contract_text(transfer.get("stage"))
            target_entry = by_id.get(to_stage) if to_stage else None
            if to_stage and not target_entry:
                # A transfer may point at a stage in another task type; keep it raw.
                pass
            to_type = _contract_text(
                transfer.get("task_type") or transfer.get("type")
            )
            to_assignee = _contract_text(
                transfer.get("role") or transfer.get("assignee")
            )
            to_dispatch = _contract_text(transfer.get("dispatch"))
        elif raw.get("action") is not None:
            action = _contract_norm_action(raw.get("action"))
            to_stage = _contract_text(
                raw.get("to_stage") or raw.get("stage") or raw.get("stage_id")
            )
            to_outcome = _contract_text(
                raw.get("to_outcome") or raw.get("outcome")
            )
            to_type = _contract_text(raw.get("to_type") or raw.get("task_type"))
            to_assignee = _contract_text(
                raw.get("to_assignee") or raw.get("assignee")
            )

        label = label or _contract_text(raw.get("label")) or _contract_text(
            raw.get("title")
        )
        route = {"on": outcome, "action": action}
        if to_stage is not None:
            route["to_stage"] = to_stage
        if to_outcome is not None:
            route["to_outcome"] = to_outcome
        if to_type is not None:
            route["to_type"] = to_type
        if to_assignee is not None:
            route["to_assignee"] = to_assignee
        if to_dispatch is not None:
            route["to_dispatch"] = to_dispatch
        if label is not None:
            route["label"] = label
        for key in (
            "priority",
            "require_evidence",
            "evidence_must_be_written",
            "require_reason",
        ):
            if key in raw:
                value = raw.get(key)
                if key == "priority":
                    value = _contract_text(value)
                elif isinstance(value, bool):
                    pass
                else:
                    continue
                if value is not None:
                    route[key] = value
        routes.append(route)
    return routes


def _contract_stage_entries(type_definition):
    if not isinstance(type_definition, dict):
        return []
    raw = type_definition.get("stages")
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, list):
        pairs = [(None, item) for item in raw]
    else:
        return []
    entries = []
    for position, (key, value) in enumerate(pairs, start=1):
        if isinstance(value, str):
            stage_id = value.strip()
            data = {}
        elif isinstance(value, dict):
            data = value
            stage_id = data.get("id") or data.get("stage") or data.get("key")
            if not isinstance(stage_id, str) or not stage_id:
                stage_id = key if isinstance(key, str) else None
        else:
            continue
        if not isinstance(stage_id, str) or not stage_id:
            continue
        title = (
            _contract_text(data.get("title"))
            or _contract_text(data.get("name"))
            or stage_id
        )
        entries.append({
            "id": stage_id,
            "title": title,
            "description": _contract_text(data.get("description")),
            "guide": _contract_text(data.get("guide")),
            "index": position,
            "assignee": _contract_text(data.get("assignee")),
            "dispatch": _contract_text(data.get("dispatch")),
            "preemptible": _contract_bool(data.get("preemptible")),
            "priority": _contract_text(data.get("priority")),
            "result_schema": _contract_stage_result_schema(data),
            "routes": [],
        })
    for entry in entries:
        raw_stage = None
        if isinstance(raw, dict):
            raw_stage = raw.get(entry["id"])
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and (
                    item.get("id") == entry["id"]
                    or item.get("stage") == entry["id"]
                    or item.get("key") == entry["id"]
                ):
                    raw_stage = item
                    break
        entry["routes"] = _contract_stage_routes(
            raw_stage if isinstance(raw_stage, dict) else {}, entry["id"], entries
        )
    return entries


def _contract_outcome_defs(type_definition, stage_entries=None):
    stage_entries = stage_entries if stage_entries is not None else _contract_stage_entries(type_definition)
    outcomes = []
    labels = {}
    if isinstance(type_definition, dict):
        raw_labels = type_definition.get("outcome_labels")
        if isinstance(raw_labels, dict):
            for key, value in raw_labels.items():
                text = _contract_text(value)
                if isinstance(key, str) and key and text:
                    labels[key] = text
        raw = type_definition.get("outcomes")
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item and item not in outcomes:
                    outcomes.append(item)
                elif isinstance(item, dict):
                    value = _contract_text(item.get("id") or item.get("name"))
                    if value and value not in outcomes:
                        outcomes.append(value)
                    text = _contract_text(item.get("label") or item.get("title"))
                    if value and text:
                        labels[value] = text
        elif isinstance(raw, dict):
            for key, value in raw.items():
                if not isinstance(key, str) or not key:
                    continue
                if key not in outcomes:
                    outcomes.append(key)
                if isinstance(value, dict):
                    text = _contract_text(value.get("label") or value.get("title"))
                else:
                    text = _contract_text(value)
                if text:
                    labels[key] = text
    for stage in stage_entries:
        for route in stage.get("routes") or ():
            outcome = route.get("on")
            if isinstance(outcome, str) and outcome and outcome not in outcomes:
                outcomes.append(outcome)
    return outcomes, labels


def _contract_priorities(spec, type_definition=None):
    raw = None
    if isinstance(type_definition, dict) and type_definition.get("priorities") is not None:
        raw = type_definition.get("priorities")
    elif isinstance(spec, dict) and spec.get("priorities") is not None:
        raw = spec.get("priorities")
    entries = []
    if isinstance(raw, dict):
        for code, value in raw.items():
            if not isinstance(code, str) or not code.strip():
                continue
            label = None
            rank = None
            if isinstance(value, dict):
                label = _contract_text(value.get("label") or value.get("title"))
                rank = _contract_int(value.get("rank"))
                if rank is None:
                    rank = _contract_int(value.get("order"))
            else:
                label = _contract_text(value)
            entries.append({"id": code.strip(), "label": label, "rank": rank})
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                code = item.strip()
                label = None
                rank = None
            elif isinstance(item, dict):
                code = _contract_text(item.get("id") or item.get("code") or item.get("name"))
                label = _contract_text(item.get("label") or item.get("title"))
                rank = _contract_int(item.get("rank"))
                if rank is None:
                    rank = _contract_int(item.get("order"))
            else:
                continue
            if not code:
                continue
            entries.append({"id": code, "label": label, "rank": rank})
    if not entries:
        entries = [
            {"id": code, "label": None, "rank": index}
            for index, code in enumerate(_TASK_PRIORITY_ORDER)
        ]
    for position, entry in enumerate(entries):
        if entry["rank"] is None:
            code = entry["id"].upper()
            entry["rank"] = (
                _TASK_PRIORITY_ORDER.index(code)
                if code in _TASK_PRIORITY_ORDER
                else position
            )
    return entries


def _contract_priority_info(spec, type_definition, stage_data, raw_priority):
    raw = raw_priority
    if raw is None:
        return {"priority": None, "priority_label": None, "priority_rank": None}
    if not isinstance(raw, str) or not raw.strip():
        return {"priority": None, "priority_label": None, "priority_rank": None}
    code = raw.strip()
    upper = code.upper()
    definitions = _contract_priorities(spec, type_definition)
    by_id = {item["id"].upper(): item for item in definitions}
    definition = by_id.get(upper)
    if definition is not None:
        return {
            "priority": definition["id"],
            "priority_label": definition.get("label") or definition["id"],
            "priority_rank": definition.get("rank"),
        }
    return {"priority": code, "priority_label": None, "priority_rank": None}


def _contract_priority_history(visible_domain):
    raw = visible_domain.get("priority_history")
    if not isinstance(raw, list):
        return []
    history = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry = {
            "from": _contract_text(item.get("from") or item.get("old")),
            "to": _contract_text(item.get("to") or item.get("new")),
            "reason": _contract_text(item.get("reason")),
            "at": item.get("at") if isinstance(item.get("at"), str) else None,
        }
        if all(value is None for value in entry.values()):
            continue
        history.append(entry)
        if len(history) >= 200:
            break
    return history


def _contract_lifecycle_bucket(spec, raw_status):
    if not isinstance(raw_status, str):
        return None
    key = raw_status.strip().lower()
    if key in _TASK_LIFECYCLE_NORMALIZED:
        return _TASK_LIFECYCLE_NORMALIZED[key]
    if isinstance(spec, dict):
        mapping = spec.get("lifecycle_map")
        if isinstance(mapping, dict):
            mapped = mapping.get(key)
            if isinstance(mapped, str) and mapped in NORMALIZED_STATES:
                return mapped
    return None


def _contract_task_kind(type_id, type_definition, outcome=None):
    if isinstance(type_definition, dict):
        explicit = _contract_text(type_definition.get("kind"))
        if explicit in {"task", "review"}:
            return explicit
    name = (type_id or "").lower()
    if any(
        word in name
        for word in ("review", "verify", "audit", "check", "judge", "approve")
    ):
        return "review"
    if isinstance(type_definition, dict):
        outcomes = {
            item.strip().lower()
            for item in (type_definition.get("outcomes") or ())
            if isinstance(item, str)
        }
        if outcomes & {"accepted", "rejected", "revise", "needs_revision", "approved"}:
            return "review"
    return "task"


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
    workflow_task=None,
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
        params = {"slot": seat["label"]}
        if isinstance(raw_status, str):
            params["status"] = raw_status
        wf_mapped = _workflow_outcome_info(raw_status, workflow_task)
        if wf_mapped is not None:
            if wf_mapped["next_kind"]:
                params["next_kind"] = wf_mapped["next_kind"]
            return _candidate(
                wf_mapped["normalized"],
                wf_mapped["outcome"],
                wf_mapped["reason_code"],
                params,
            )
        mapped = _map_outcome(raw_status)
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
    workflow_task=None,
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
                workflow_task=workflow_task,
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
        wf_mapped = _workflow_outcome_info(raw_status, workflow_task)
        if wf_mapped is not None:
            normalized = wf_mapped["normalized"]
            if not any(candidate["status"] == normalized for candidate in candidates):
                params = {"status": raw_status}
                if wf_mapped["next_kind"]:
                    params["next_kind"] = wf_mapped["next_kind"]
                candidate = _candidate(
                    normalized, wf_mapped["outcome"], wf_mapped["reason_code"], params
                )
                candidate["scope"] = "record"
                candidates.append(candidate)
        else:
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


def _workflow_ticket_def(config, material, visible_record):
    wf = workflow_spec(config)
    if not wf or wf.get("material") != material:
        return None, None
    domain = visible_record.get("domain") if isinstance(visible_record.get("domain"), dict) else {}
    ticket_kind = domain.get("kind")
    if not isinstance(ticket_kind, str) or not ticket_kind:
        return None, None
    return ticket_kind, workflow_task_definition(config, ticket_kind)


def _workflow_is_review(ticket_kind, definition):
    name = (ticket_kind or "").lower()
    if any(word in name for word in ("review", "verify", "audit", "check", "judge", "approve")):
        return True
    outcomes = {
        item.strip().lower()
        for item in (definition.get("outcomes") or ())
        if isinstance(item, str)
    }
    return bool(
        outcomes & {"accepted", "rejected", "revise", "needs_revision", "approved"}
    )


def _material_label(config, material):
    states = getattr(config, "states", None)
    spec = states.get(material) if isinstance(states, dict) else None
    if isinstance(spec, dict) and isinstance(spec.get("name"), str) and spec["name"].strip():
        return spec["name"].strip()
    return material


def _contract_lifecycle_analysis(
    visible_record,
    visible_domain,
    claims,
    executions,
    instances,
    local_executions,
    spec,
):
    record_state = visible_record.get("record_state")
    raw = visible_record.get("status")
    if raw is None and isinstance(visible_domain, dict):
        raw = visible_domain.get("lifecycle_status")
    raw_key = raw.strip().lower() if isinstance(raw, str) and raw.strip() else None
    active_executions = _active_executions_count(
        executions, instances, local_executions
    )
    has_claim = _claims_present(claims)
    counts = _empty_counts()
    reason_params = {}

    if record_state == "void":
        lifecycle_status = "cancelled"
        normalized = "cancelled"
        reason_code = "record_void"
    elif raw_key in _TASK_TERMINAL_LIFECYCLES:
        lifecycle_status = raw_key
        normalized = _TASK_LIFECYCLE_NORMALIZED[raw_key]
        reason_code = f"lifecycle_{raw_key}"
    elif active_executions > 0:
        lifecycle_status = "active"
        normalized = "active"
        reason_code = "execution_active"
        reason_params = {"count": active_executions}
    elif has_claim:
        lifecycle_status = "claimed"
        normalized = "active"
        reason_code = "claim_active"
    elif raw_key in _TASK_LIFECYCLE_NORMALIZED:
        lifecycle_status = raw_key
        normalized = _TASK_LIFECYCLE_NORMALIZED[raw_key]
        reason_code = f"lifecycle_{raw_key}"
    elif raw_key:
        mapped = _contract_lifecycle_bucket(spec, raw_key)
        lifecycle_status = raw_key
        normalized = mapped or "unknown"
        reason_code = f"lifecycle_{raw_key}" if mapped else "lifecycle_unmapped"
    else:
        lifecycle_status = "unknown"
        normalized = "unknown"
        reason_code = "missing_lifecycle"

    if normalized in counts:
        counts[normalized] = 1
    return {
        "normalized": normalized,
        "outcome": None,
        "raw_status": raw,
        "record_state": record_state,
        "reason_code": reason_code,
        "reason_params": reason_params,
        "counts_by_status": counts,
        "seat_states": {},
        "lifecycle_status": lifecycle_status,
        "lifecycle_status_raw": raw,
        "active_executions": active_executions,
        "has_claim": has_claim,
    }


def _contract_claim_count(claims):
    count = 0
    if isinstance(claims, Mapping):
        values = claims.values()
    else:
        values = claims or ()
    for value in values:
        if (
            isinstance(value, (list, tuple))
            and len(value) == 2
            and isinstance(value[1], dict)
        ):
            value = value[1]
        if isinstance(value, dict):
            count += 1
    return count


def _contract_claim_view(claims):
    values = claims or ()
    if isinstance(claims, Mapping):
        values = claims.items()
    for item in values:
        claim = item[1] if isinstance(item, (list, tuple)) and len(item) == 2 else item
        if not isinstance(claim, dict):
            continue
        view = {
            field: claim.get(field)
            for field in (
                "claim_id",
                "instance_id",
                "node_id",
                "role_id",
                "claimed_at",
                "mode",
            )
            if claim.get(field) is not None
        }
        return view
    return None


def _contract_assignee_view(
    config, visible_domain, type_definition, stage_data, claim_view, executions
):
    raw = visible_domain.get("assignee") if isinstance(visible_domain, dict) else None
    role_id = None
    instance_id = None
    display = None
    if isinstance(raw, str) and raw.strip():
        role_id = raw.strip()
    elif isinstance(raw, dict):
        role_id = _contract_text(
            raw.get("role_id") or raw.get("role") or raw.get("id")
        )
        instance_id = _contract_text(raw.get("instance_id"))
        display = _contract_text(raw.get("label") or raw.get("name"))
    if role_id is None and isinstance(claim_view, dict):
        role_id = _contract_text(claim_view.get("role_id"))
        instance_id = instance_id or _contract_text(claim_view.get("instance_id"))
    if role_id is None:
        for entry in executions or ():
            execution = (
                entry[1]
                if isinstance(entry, (list, tuple)) and len(entry) == 2
                else entry
            )
            if not isinstance(execution, dict):
                continue
            role_id = _contract_text(execution.get("role_id"))
            instance_id = instance_id or _contract_text(execution.get("instance_id"))
            if role_id or instance_id:
                break
    if role_id is None and instance_id is None and display is None:
        return None
    role_label = _role_label(config, role_id) if role_id else display
    if role_id and not role_label:
        role_label = role_id
    return {
        "role_id": role_id,
        "role_label": role_label,
        "instance_id": instance_id,
    }


def _contract_dispatch_view(
    visible_domain,
    type_definition,
    stage_data,
    claims,
    lifecycle_status,
    normalized_status,
):
    raw = visible_domain.get("dispatch") if isinstance(visible_domain, dict) else None
    mode = None
    label = None
    if isinstance(raw, str):
        mode = _contract_text(raw)
    elif isinstance(raw, dict):
        mode = _contract_text(raw.get("mode") or raw.get("kind"))
        label = _contract_text(raw.get("label") or raw.get("title"))
    claim_state = None
    if _claims_present(claims):
        claim_state = "claimed"
    elif mode == "claimed":
        if (
            lifecycle_status in _TASK_TERMINAL_LIFECYCLES
            or normalized_status in {"completed", "cancelled"}
        ):
            claim_state = "unavailable"
        else:
            claim_state = "claimable"
    dispatch = {"mode": mode, "claim_state": claim_state}
    if label:
        dispatch["label"] = label
    return dispatch


def _contract_stage_summary(stage_entry, total, raw_stage_id):
    if isinstance(stage_entry, dict):
        return {
            "id": stage_entry["id"],
            "title": stage_entry["title"],
            "index": stage_entry["index"],
            "total": total,
        }
    raw = raw_stage_id if isinstance(raw_stage_id, str) and raw_stage_id else None
    return {"id": raw, "title": raw, "index": None, "total": total}


def _contract_stage_detail(stage_entry, total, raw_stage_id, attempt=None):
    if isinstance(stage_entry, dict):
        return {
            "id": stage_entry["id"],
            "title": stage_entry["title"],
            "description": stage_entry.get("description"),
            "index": stage_entry["index"],
            "total": total,
            "known": True,
            "attempt": attempt,
            "result_schema": copy.deepcopy(stage_entry.get("result_schema") or []),
            "routes": copy.deepcopy(stage_entry.get("routes") or []),
        }
    raw = raw_stage_id if isinstance(raw_stage_id, str) and raw_stage_id else None
    return {
        "id": raw,
        "title": raw,
        "description": None,
        "index": None,
        "total": total,
        "known": False,
        "attempt": attempt,
        "result_schema": [],
        "routes": [],
    }


def _contract_ref_values(raw):
    ref = _source_tuple(raw)
    if ref is None and isinstance(raw, Mapping):
        material = raw.get("material")
        record_id = raw.get("record_id") or raw.get("id")
        if (
            isinstance(material, str)
            and material
            and isinstance(record_id, str)
            and record_id
        ):
            ref = (material, record_id)
    if ref is None:
        return None
    material, record_id = ref
    pinned = _pin_revision(raw) if isinstance(raw, dict) else None
    kind = _contract_text(raw.get("kind")) if isinstance(raw, dict) else None
    return material, record_id, pinned, kind


def _contract_ref_projection(
    raw,
    *,
    state,
    operator,
    acl,
    subject_cache,
    open_task,
    config,
):
    extracted = _contract_ref_values(raw)
    if extracted is None:
        return None
    material, record_id, pinned, kind = extracted
    result = {"material": material, "record_id": record_id, "readable": False}
    if kind:
        result["kind"] = kind
    if state is None:
        return result
    cache = subject_cache if isinstance(subject_cache, dict) else {}
    ref = (material, record_id)
    if ref not in cache:
        cache[ref] = _source_context(state, operator, acl, material, record_id)
    context = cache[ref]
    if context is None:
        return result
    raw_record, visible_record = context
    current = raw_record.get("_revision")
    if not isinstance(current, int) or isinstance(current, bool):
        current = None
    record_state = visible_record.get("record_state")
    title, _summary, _source = _extract_title_summary(
        material, record_id, visible_record
    )
    stale = bool(
        open_task
        and (
            record_state != "active"
            or (
                pinned is not None
                and current is not None
                and current != pinned
            )
        )
    )
    states = getattr(config, "states", None)
    schema = states.get(material) if isinstance(states, dict) else None
    show_in_web = bool(
        isinstance(schema, dict) and schema.get("show_in_web", True)
    )
    result.update({
        "readable": True,
        "title": title,
        "pinned_revision": pinned,
        "current_revision": current,
        "record_state": record_state,
        "stale": stale,
        "show_in_web": show_in_web,
    })
    return result


def _contract_raw_evidence_refs(visible_domain, stage_entries):
    raw_refs = []
    top = visible_domain.get("evidence_refs")
    if isinstance(top, list):
        raw_refs.extend(top)
    for entry in stage_entries:
        refs = entry.get("evidence_refs")
        if isinstance(refs, list):
            raw_refs.extend(refs)
    unique = []
    seen = set()
    for raw in raw_refs:
        extracted = _contract_ref_values(raw)
        if extracted is None:
            continue
        key = (extracted[0], extracted[1])
        if key in seen:
            continue
        seen.add(key)
        unique.append(raw)
    return unique


def _contract_stage_result_entries(visible_domain):
    raw = visible_domain.get("stage_results")
    if not isinstance(raw, list):
        return []
    entries = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        refs = item.get("evidence_refs")
        entry = {
            "stage": _contract_text(item.get("stage") or item.get("stage_id")),
            "attempt": _contract_int(item.get("attempt")),
            "outcome": (
                item.get("outcome")
                if isinstance(item.get("outcome"), str)
                else None
            ),
            "result": (
                _sanitize_public_value(item.get("result"))
                if "result" in item
                else None
            ),
            "reason": _contract_text(item.get("reason")),
            "evidence_refs": list(refs) if isinstance(refs, list) else [],
            "at": item.get("at") if isinstance(item.get("at"), str) else None,
            "actor": (
                _sanitize_public_value(item.get("actor"))
                if isinstance(item.get("actor"), (dict, list, str))
                else None
            ),
            "transition": (
                _sanitize_public_value(item.get("transition"))
                if isinstance(item.get("transition"), (dict, list, str))
                else None
            ),
        }
        entries.append(entry)
    if entries and all(
        isinstance(entry.get("at"), str) and entry.get("at")
        for entry in entries
    ):
        entries.sort(key=lambda entry: entry["at"])
    return entries


def _contract_project_stage_results(
    stage_entries,
    *,
    state,
    operator,
    acl,
    subject_cache,
    open_task,
    config,
):
    projected = []
    for entry in stage_entries:
        copy_entry = {
            key: value
            for key, value in entry.items()
            if key != "evidence_refs"
        }
        refs = []
        for raw in entry.get("evidence_refs") or ():
            view = _contract_ref_projection(
                raw,
                state=state,
                operator=operator,
                acl=acl,
                subject_cache=subject_cache,
                open_task=open_task,
                config=config,
            )
            if view is not None:
                refs.append(view)
        copy_entry["evidence_refs"] = refs
        projected.append(copy_entry)
    return projected


def _contract_evidence_projection(
    visible_domain,
    stage_entries,
    *,
    state,
    operator,
    acl,
    subject_cache,
    open_task,
    config,
):
    refs = []
    for raw in _contract_raw_evidence_refs(visible_domain, stage_entries):
        view = _contract_ref_projection(
            raw,
            state=state,
            operator=operator,
            acl=acl,
            subject_cache=subject_cache,
            open_task=open_task,
            config=config,
        )
        if view is not None:
            refs.append(view)
    return refs


def _contract_outcome_label(type_definition, outcome):
    if not isinstance(outcome, str) or not outcome:
        return None
    _outcomes, labels = _contract_outcome_defs(type_definition or {})
    return labels.get(outcome)


def _contract_transfer_info(
    visible_domain,
    stage_entries,
    *,
    state,
    operator,
    acl,
    subject_cache,
    config,
):
    candidate = None
    at = None
    reason = None
    if isinstance(visible_domain, dict):
        explicit = (
            visible_domain.get("transfer")
            or visible_domain.get("transfer_link")
            or visible_domain.get("transferred_to")
        )
        if isinstance(explicit, (dict, str)):
            candidate = explicit
    if candidate is None:
        for entry in reversed(stage_entries):
            transition = entry.get("transition")
            if isinstance(transition, dict):
                nested_transfer = transition.get("transfer")
                if isinstance(nested_transfer, dict):
                    candidate = {**nested_transfer, "action": "transfer"}
                    at = entry.get("at")
                    reason = entry.get("reason")
                    break
                action = str(
                    transition.get("action")
                    or transition.get("kind")
                    or transition.get("type")
                    or ""
                ).strip().lower()
                if action in {"transfer", "handoff", "delegate"} or any(
                    key in transition
                    for key in (
                        "task_ref",
                        "target_task_id",
                        "to_task",
                        "transfer_to",
                        "task_id",
                    )
                ):
                    candidate = transition
                    at = entry.get("at")
                    reason = entry.get("reason")
                    break
            elif isinstance(transition, str) and transition.strip().lower() in {
                "transfer",
                "handoff",
            }:
                candidate = {"action": "transfer"}
                at = entry.get("at")
                reason = entry.get("reason")
                break
    if candidate is None:
        return None
    raw = candidate if isinstance(candidate, dict) else {"target": candidate}
    target = (
        raw.get("target_task")
        or raw.get("to_task")
        or raw.get("task_ref")
        or raw.get("target")
        or raw.get("to")
        or raw.get("transfer_to")
    )
    target_task_id = _contract_text(
        raw.get("target_task_id") or raw.get("to_task_id")
    )
    if (
        target_task_id is None
        and isinstance(raw.get("task_id"), str)
        and raw["task_id"].startswith(TASK_ID_PREFIX)
    ):
        target_task_id = raw["task_id"].strip()
    ref = _source_tuple(target)
    if ref is None and isinstance(target, Mapping):
        material = target.get("material")
        record_id = target.get("record_id") or target.get("id")
        if (
            isinstance(material, str)
            and material
            and isinstance(record_id, str)
            and record_id
        ):
            ref = (material, record_id)
    if target_task_id and ref is None:
        try:
            ref = decode_task_id(target_task_id)
        except ResearchError:
            ref = None
    if ref is not None and target_task_id is None:
        try:
            target_task_id = encode_task_id(ref[0], ref[1])
        except ResearchError:
            target_task_id = None
    result = {
        "target_task_id": target_task_id,
        "target": (
            {"material": ref[0], "record_id": ref[1]} if ref is not None else None
        ),
        "readable": False,
        "at": (
            at
            if isinstance(at, str)
            else (raw.get("at") if isinstance(raw.get("at"), str) else None)
        ),
        "reason": _contract_text(raw.get("reason")) or reason,
    }
    role = _contract_text(
        raw.get("role") or raw.get("assignee") or raw.get("to_role")
    )
    if role:
        result["assignee"] = {
            "role_id": role,
            "role_label": _role_label(config, role),
        }
    stage_id = _contract_text(raw.get("stage") or raw.get("to_stage"))
    if stage_id:
        result["stage_id"] = stage_id
    if ref is not None and state is not None:
        cache = subject_cache if isinstance(subject_cache, dict) else {}
        if ref not in cache:
            cache[ref] = _source_context(state, operator, acl, ref[0], ref[1])
        context = cache[ref]
        if context is not None:
            _raw_target, visible_target = context
            title, _summary, _source = _extract_title_summary(
                ref[0], ref[1], visible_target
            )
            result["readable"] = True
            result["title"] = title
    return result


def _contract_task_type_view(config, spec, type_id, type_definition):
    if not isinstance(type_id, str) or not type_id:
        return None
    entries = (
        _contract_stage_entries(type_definition)
        if isinstance(type_definition, dict)
        else []
    )
    outcomes, labels = _contract_outcome_defs(type_definition or {}, entries)
    stages = []
    for entry in entries:
        stages.append({
            "id": entry["id"],
            "title": entry["title"],
            "description": entry["description"],
            "guide": entry["guide"],
            "index": entry["index"],
            "assignee": entry["assignee"],
            "assignee_label": (
                _role_label(config, entry["assignee"])
                if entry.get("assignee")
                else None
            ),
            "dispatch": entry["dispatch"],
            "preemptible": entry["preemptible"],
            "priority": entry["priority"],
            "result_schema": copy.deepcopy(entry["result_schema"]),
            "routes": copy.deepcopy(entry["routes"]),
        })
    input_schema = (
        _contract_field_schema(type_definition.get("input"))
        if isinstance(type_definition, dict)
        else []
    )
    return {
        "id": type_id,
        "title": _contract_type_title(type_definition, type_id),
        "description": _contract_type_description(type_definition),
        "guide": (
            _contract_text(type_definition.get("guide"))
            if isinstance(type_definition, dict)
            else None
        ),
        "known": isinstance(type_definition, dict),
        "initial_stage": _contract_initial_stage(type_definition, entries),
        "assignee": (
            _contract_text(type_definition.get("assignee"))
            if isinstance(type_definition, dict)
            else None
        ),
        "dispatch": (
            _contract_text(type_definition.get("dispatch"))
            if isinstance(type_definition, dict)
            else None
        ),
        "preemptible": (
            _contract_bool(type_definition.get("preemptible"))
            if isinstance(type_definition, dict)
            else None
        ),
        "initial_priority": (
            _contract_text(type_definition.get("initial_priority"))
            if isinstance(type_definition, dict)
            else None
        ),
        "input_schema": input_schema,
        "stages": stages,
        "outcomes": outcomes,
        "outcome_labels": labels,
        "priorities": _contract_priorities(spec, type_definition),
    }


def _build_contract_task_view(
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
    state=None,
    operator=False,
    acl=None,
    subject_cache=None,
    include_detail=False,
):
    spec = _task_contract_spec(config) or {}
    visible_domain = (
        visible_record.get("domain")
        if isinstance(visible_record.get("domain"), dict)
        else {}
    )
    type_id = _contract_text(visible_domain.get("kind"))
    type_definition = _contract_type_definition(spec, type_id)
    type_title = _contract_type_title(type_definition, type_id) if type_id else None
    type_description = (
        _contract_type_description(type_definition) if type_id else None
    )
    stage_entries = _contract_stage_entries(type_definition)
    stage_by_id = {entry["id"]: entry for entry in stage_entries}
    raw_stage_id = _contract_text(visible_domain.get("stage"))
    stage_entry = stage_by_id.get(raw_stage_id) if raw_stage_id else None
    stage_attempt = _contract_int(visible_domain.get("stage_attempt"))

    claims_for_lifecycle = claims if isinstance(claims, (list, tuple, Mapping)) else ()
    executions_for_lifecycle = executions if isinstance(executions, (list, tuple)) else ()
    lifecycle = _contract_lifecycle_analysis(
        visible_record,
        visible_domain,
        claims_for_lifecycle,
        executions_for_lifecycle,
        instances,
        local_executions,
        spec,
    )
    claim_view = _contract_claim_view(claims)
    assignee = _contract_assignee_view(
        config,
        visible_domain,
        type_definition,
        stage_entry,
        claim_view,
        executions,
    )
    dispatch = _contract_dispatch_view(
        visible_domain,
        type_definition,
        stage_entry,
        claims,
        lifecycle["lifecycle_status"],
        lifecycle["normalized"],
    )
    outcome = (
        visible_domain.get("outcome")
        if isinstance(visible_domain.get("outcome"), str)
        else None
    )
    outcome_label = _contract_outcome_label(type_definition, outcome)
    priority = _contract_priority_info(
        spec,
        type_definition,
        stage_entry,
        visible_domain.get("priority"),
    )

    title, summary, title_source = _extract_title_summary(
        material, record_id, visible_record
    )
    if title_source == "fallback" and type_title:
        title = f"{type_title} · {record_id}"[:240]
        title_source = "task_type"

    kind = _contract_task_kind(type_id, type_definition, outcome)
    kind_label = _KIND_LABELS.get(kind, kind)

    role_ids = set()
    for event in events or ():
        if not isinstance(event, dict):
            continue
        event_roles = event.get("roles")
        if isinstance(event_roles, dict):
            role_ids.update(
                role for role in event_roles if isinstance(role, str) and role
            )
    if assignee and assignee.get("role_id"):
        role_ids.add(assignee["role_id"])
    if isinstance(claim_view, dict) and claim_view.get("role_id"):
        role_ids.add(claim_view["role_id"])
    if isinstance(stage_entry, dict) and stage_entry.get("assignee"):
        role_ids.add(stage_entry["assignee"])
    if isinstance(type_definition, dict) and type_definition.get("assignee"):
        role_ids.add(type_definition["assignee"])
    for entry in executions or ():
        execution = (
            entry[1]
            if isinstance(entry, (list, tuple)) and len(entry) == 2
            else entry
        )
        if isinstance(execution, dict) and isinstance(execution.get("role_id"), str):
            role_ids.add(execution["role_id"])
    roles = [
        {"id": role_id, "label": _role_label(config, role_id)}
        for role_id in sorted(role_ids)
    ]

    stage_result_entries = _contract_stage_result_entries(visible_domain)
    evidence_raw_count = len(
        _contract_raw_evidence_refs(visible_domain, stage_result_entries)
    )
    claim_count = _contract_claim_count(claims)
    assignments_count = claim_count
    if not assignments_count and assignee and assignee.get("role_id"):
        assignments_count = 1
    elif not assignments_count and (executions or claim_view):
        assignments_count = 1

    rule_ids = sorted({
        event.get("trigger_id")
        for event in events or ()
        if isinstance(event, dict)
        and isinstance(event.get("trigger_id"), str)
        and event.get("trigger_id")
    })
    view = {
        "task_id": encode_task_id(material, record_id),
        "projection": _TASK_CONTRACT_PROJECTION,
        "title": title,
        "title_source": title_source,
        "summary": summary,
        "kind": kind,
        "kind_label": kind_label,
        "type_id": type_id,
        "type_title": type_title,
        "type_description": type_description,
        "source": {
            "material": material,
            "record_id": record_id,
            "rule_ids": rule_ids,
        },
        "lifecycle_status": lifecycle["lifecycle_status"],
        "lifecycle_status_raw": lifecycle["lifecycle_status_raw"],
        "normalized_status": lifecycle["normalized"],
        "outcome": outcome,
        "outcome_label": outcome_label,
        "status_reason_code": lifecycle["reason_code"],
        "status_reason_params": copy.deepcopy(lifecycle["reason_params"]),
        "raw_status": visible_record.get("status"),
        "record_state": visible_record.get("record_state"),
        "created_at": visible_record.get("created_at"),
        "updated_at": visible_record.get("updated_at"),
        "revision": raw_record.get("_revision") if isinstance(raw_record, dict) else None,
        "priority": priority["priority"],
        "priority_label": priority["priority_label"],
        "priority_rank": priority["priority_rank"],
        "stage": _contract_stage_summary(stage_entry, len(stage_entries), raw_stage_id),
        "dispatch": dispatch,
        "assignee": assignee,
        "roles": roles,
        "active_executions": lifecycle["active_executions"],
        "assignments_count": assignments_count,
        "stage_results_count": len(stage_result_entries),
        "evidence_refs_count": evidence_raw_count,
        "occurrences_count": len(events or ()),
        "actions": [],
    }

    if include_detail:
        cache = subject_cache if isinstance(subject_cache, dict) else {}
        open_task = (
            lifecycle["lifecycle_status"] not in _TASK_TERMINAL_LIFECYCLES
            and lifecycle["normalized"] not in {"completed", "cancelled"}
        )
        detail_stage = _contract_stage_detail(
            stage_entry, len(stage_entries), raw_stage_id, attempt=stage_attempt
        )
        if isinstance(stage_entry, dict):
            detail_stage["assignee"] = stage_entry.get("assignee")
            detail_stage["assignee_label"] = (
                _role_label(config, stage_entry["assignee"])
                if stage_entry.get("assignee")
                else None
            )
            detail_stage["dispatch"] = stage_entry.get("dispatch")
        projected_results = _contract_project_stage_results(
            stage_result_entries,
            state=state,
            operator=operator,
            acl=acl,
            subject_cache=cache,
            open_task=open_task,
            config=config,
        )
        evidence_refs = _contract_evidence_projection(
            visible_domain,
            stage_result_entries,
            state=state,
            operator=operator,
            acl=acl,
            subject_cache=cache,
            open_task=open_task,
            config=config,
        )
        waiting_raw = visible_domain.get("waiting_reason")
        waiting_reason = (
            _sanitize_public_value(waiting_raw)
            if isinstance(waiting_raw, (str, dict, list))
            else None
        )
        view.update({
            "stage": detail_stage,
            "task_type": _contract_task_type_view(
                config, spec, type_id, type_definition
            ),
            "stage_results": projected_results,
            "priority_history": _contract_priority_history(visible_domain),
            "waiting_reason": waiting_reason,
            "input": _visible_domain_block(visible_domain, "input"),
            "evidence_refs": evidence_refs,
            "claim": claim_view,
            "transfer": _contract_transfer_info(
                visible_domain,
                stage_result_entries,
                state=state,
                operator=operator,
                acl=acl,
                subject_cache=cache,
                config=config,
            ),
        })
    return view, lifecycle


def _build_task_contract_summary(config, views):
    spec = _task_contract_spec(config)
    if spec is None:
        return None
    material = _task_contract_material(config)
    types_out = []
    for type_id, definition in _contract_types(spec).items():
        if not isinstance(type_id, str) or not type_id:
            continue
        type_definition = definition if isinstance(definition, dict) else {}
        entries = _contract_stage_entries(type_definition)
        outcomes, labels = _contract_outcome_defs(type_definition, entries)
        types_out.append({
            "id": type_id,
            "title": _contract_type_title(type_definition, type_id),
            "description": _contract_type_description(type_definition),
            "initial_stage": _contract_initial_stage(type_definition, entries),
            "stages": [
                {
                    "id": entry["id"],
                    "title": entry["title"],
                    "description": entry["description"],
                    "index": entry["index"],
                }
                for entry in entries
            ],
            "outcomes": outcomes,
            "outcome_labels": labels,
        })
    return {
        "material": material,
        "material_label": _material_label(config, material),
        "types": types_out,
        "priorities": _contract_priorities(spec),
    }


def _subject_info(
    state,
    operator,
    acl,
    config,
    visible_record,
    raw_status,
    normalized_status,
    subject_cache,
):
    domain = visible_record.get("domain") if isinstance(visible_record.get("domain"), dict) else {}
    ref = _source_tuple(domain.get("subject"))
    if ref is None:
        return None
    sub_mat, sub_id = ref
    pinned = domain.get("subject_revision")
    if not isinstance(pinned, int) or isinstance(pinned, bool):
        pinned = None
    mat_label = _material_label(config, sub_mat)
    if ref not in subject_cache:
        subject_cache[ref] = _source_context(state, operator, acl, sub_mat, sub_id)
    context = subject_cache[ref]
    states = getattr(config, "states", None)
    schema = states.get(sub_mat) if isinstance(states, dict) else None
    show_in_web = bool(isinstance(schema, dict) and schema.get("show_in_web", True))
    if context is None:
        return {
            "material": sub_mat,
            "material_label": mat_label,
            "record_id": sub_id,
            "title": None,
            "readable": False,
            "show_in_web": False,
            "pinned_revision": pinned,
            "current_revision": None,
            "record_state": None,
            "stale": False,
        }
    raw_sub, vis_sub = context
    sub_title, _sub_summary, _sub_src = _extract_title_summary(sub_mat, sub_id, vis_sub)
    current_rev = raw_sub.get("_revision")
    if not isinstance(current_rev, int) or isinstance(current_rev, bool):
        current_rev = None
    sub_state = vis_sub.get("record_state")
    still_open = raw_status == "pending" and normalized_status in {
        "pending",
        "active",
        "waiting",
        "needs_attention",
    }
    stale = bool(
        still_open
        and (
            sub_state != "active"
            or (
                pinned is not None
                and current_rev is not None
                and current_rev != pinned
            )
        )
    )
    return {
        "material": sub_mat,
        "material_label": mat_label,
        "record_id": sub_id,
        "title": sub_title,
        "readable": True,
        "show_in_web": show_in_web,
        "pinned_revision": pinned,
        "current_revision": current_rev,
        "record_state": sub_state,
        "stale": stale,
    }


def _parent_info(visible_record):
    domain = visible_record.get("domain") if isinstance(visible_record.get("domain"), dict) else {}
    ref = _source_tuple(domain.get("parent"))
    if ref is None:
        return None
    parent_mat, parent_id = ref
    return {
        "material": parent_mat,
        "record_id": parent_id,
        "task_id": encode_task_id(parent_mat, parent_id),
    }


def _pin_ref(pin):
    ref = _source_tuple(pin)
    if ref is not None:
        return ref
    if isinstance(pin, dict):
        material, record_id = pin.get("material"), pin.get("record_id")
        if (
            isinstance(material, str)
            and material
            and isinstance(record_id, str)
            and record_id
        ):
            return material, record_id
    return None


def _pin_revision(pin):
    if not isinstance(pin, dict):
        return None
    for key in ("revision", "pinned_revision"):
        value = pin.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _visible_domain_block(domain, key):
    """Copy one optional domain block from the ACL-projected record."""
    if not isinstance(domain, dict) or key not in domain:
        return {}
    value = domain.get(key)
    if value is None:
        return {}
    return _sanitize_public_value(value)


def _input_pins_info(
    visible_record,
    *,
    ticket_status,
    state=None,
    operator=False,
    acl=None,
    subject_cache=None,
):
    """Resolve pinned references without leaking unreadable record content."""
    domain = (
        visible_record.get("domain")
        if isinstance(visible_record, dict)
        else None
    )
    domain = domain if isinstance(domain, dict) else {}
    pins = domain.get("pins")
    if not isinstance(pins, dict):
        return []
    ticket_open = ticket_status in _OPEN_TICKET_STATUSES
    cache = subject_cache if subject_cache is not None else {}
    result = []
    for field_name, pin in pins.items():
        if not isinstance(field_name, str) or not field_name or field_name.startswith("_"):
            continue
        ref = _pin_ref(pin)
        if ref is None:
            continue
        material, record_id = ref
        pinned = _pin_revision(pin)
        context = None
        if state is not None:
            if ref not in cache:
                cache[ref] = _source_context(state, operator, acl, material, record_id)
            context = cache[ref]
        if context is None:
            result.append({
                "field": field_name,
                "material": material,
                "record_id": record_id,
                "pinned_revision": pinned,
                "current_revision": None,
                "record_state": None,
                "stale": False,
                "readable": False,
            })
            continue
        raw_pin, visible_pin = context
        current = raw_pin.get("_revision")
        if not isinstance(current, int) or isinstance(current, bool):
            current = None
        record_state = (
            visible_pin.get("record_state")
            if isinstance(visible_pin, dict)
            else None
        )
        voided = isinstance(record_state, str) and record_state != "active"
        stale = bool(
            ticket_open
            and (
                voided
                or (
                    pinned is not None
                    and current is not None
                    and current != pinned
                )
            )
        )
        result.append({
            "field": field_name,
            "material": material,
            "record_id": record_id,
            "pinned_revision": pinned,
            "current_revision": current,
            "record_state": record_state,
            "stale": stale,
            "readable": True,
        })
    return result


def _build_workflow_chain_index(wf_material, visible_records):
    """Compute chain step, latest flag, and chain size across visible workflow tickets."""
    if not wf_material:
        return {}, {}, {}
    parent_of = {}
    children_of = {}
    wf_refs = set()
    for ref, visible_record in visible_records.items():
        if ref[0] != wf_material:
            continue
        wf_refs.add(ref)
        parent = _parent_info(visible_record)
        if parent is not None:
            p_ref = (parent["material"], parent["record_id"])
            if p_ref in visible_records and p_ref != ref:
                parent_of[ref] = p_ref
                children_of.setdefault(p_ref, []).append(ref)

    meta = {}
    size_cache = {}
    for ref in wf_refs:
        step = 1
        cursor = ref
        seen = {ref}
        while cursor in parent_of and parent_of[cursor] not in seen:
            cursor = parent_of[cursor]
            seen.add(cursor)
            step += 1
        root = cursor
        if root not in size_cache:
            visited = {root}
            stack = [root]
            while stack:
                node = stack.pop()
                for child in children_of.get(node, ()):
                    if child not in visited:
                        visited.add(child)
                        stack.append(child)
            size_cache[root] = len(visited)
        meta[ref] = {
            "chain_step": step,
            "is_latest_in_chain": len(children_of.get(ref, ())) == 0,
            "chain_size": size_cache[root],
            "root_ref": root,
        }
    return meta, parent_of, children_of


def _build_workflow_summary(config, views):
    wf = workflow_spec(config)
    if not wf:
        return None
    material = wf["material"]
    counts = {
        task_kind: {
            "total": 0,
            "open_count": 0,
            "active_count": 0,
            "pending_count": 0,
            "waiting_count": 0,
            "needs_attention_count": 0,
            "completed_count": 0,
        }
        for task_kind in wf["tasks"]
    }
    for view in views:
        wf_view = view.get("workflow")
        if not isinstance(wf_view, dict):
            continue
        tk = wf_view.get("ticket_kind")
        if tk not in counts:
            continue
        bucket = counts[tk]
        bucket["total"] += 1
        st = view.get("normalized_status")
        if st == "active":
            bucket["active_count"] += 1
            bucket["open_count"] += 1
        elif st == "pending":
            bucket["pending_count"] += 1
            bucket["open_count"] += 1
        elif st == "waiting":
            bucket["waiting_count"] += 1
            bucket["open_count"] += 1
        elif st == "needs_attention":
            bucket["needs_attention_count"] += 1
            bucket["open_count"] += 1
        elif st == "completed":
            bucket["completed_count"] += 1

    tasks_out = []
    for task_kind, definition in wf["tasks"].items():
        sub = definition.get("subject")
        routes, flat_on_result = _workflow_routes_and_flat(definition)
        tasks_out.append({
            "kind": task_kind,
            "title": _workflow_title(definition, task_kind),
            "description": _workflow_description(definition),
            "guide": definition.get("guide") if isinstance(definition.get("guide"), str) else None,
            "input_schema": _workflow_field_schema(definition.get("input")),
            "output_schema": _workflow_field_schema(definition.get("output")),
            "routes": routes,
            "assignee": definition["assignee"],
            "assignee_label": _role_label(config, definition["assignee"]),
            "subject": sub,
            "subject_label": _material_label(config, sub) if isinstance(sub, str) and sub else None,
            "outcomes": list(definition.get("outcomes") or ()),
            "on_result": flat_on_result,
            "claim": definition.get("claim", "active"),
            "max_claims": definition.get("max_claims"),
            **counts[task_kind],
        })

    watchers_out = []
    for wid, rule in (wf.get("watchers") or {}).items():
        mat = rule["material"]
        watchers_out.append({
            "id": wid,
            "material": mat,
            "material_label": _material_label(config, mat),
            "where": dict(rule.get("where") or {}),
            "open": rule["open"],
        })

    return {
        "material": material,
        "material_label": _material_label(config, material),
        "tasks": tasks_out,
        "watchers": watchers_out,
    }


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
    state=None,
    operator=False,
    acl=None,
    subject_cache=None,
    chain_meta=None,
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

    wf_ticket_kind, wf_definition = _workflow_ticket_def(config, material, visible_record)

    title, summary, title_source = _extract_title_summary(
        material, record_id, visible_record
    )

    current_events = [event for event in events if not event.get("superseded")]
    relevant_events = current_events or events
    if wf_definition is not None:
        kind = "review" if _workflow_is_review(wf_ticket_kind, wf_definition) else "task"
    else:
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
        workflow_task=wf_definition,
    )

    workflow_view = None
    if wf_definition is not None:
        wf_title = _workflow_title(wf_definition, wf_ticket_kind)
        wf_description = _workflow_description(wf_definition)
        wf_routes, wf_flat_on_result = _workflow_routes_and_flat(wf_definition)
        visible_domain = (
            visible_record.get("domain")
            if isinstance(visible_record.get("domain"), dict)
            else {}
        )
        wf_subject = (
            _subject_info(
                state,
                operator,
                acl,
                config,
                visible_record,
                visible_record.get("status"),
                status_analysis["normalized"],
                subject_cache if subject_cache is not None else {},
            )
            if state is not None
            else None
        )
        wf_parent = _parent_info(visible_record)
        wf_outcome = _workflow_outcome_info(visible_record.get("status"), wf_definition)
        if wf_outcome is None and isinstance(status_analysis.get("outcome"), str):
            wf_outcome = _workflow_outcome_info(status_analysis["outcome"], wf_definition)
        if title_source == "fallback":
            if wf_subject and wf_subject.get("readable") and wf_subject.get("title"):
                rev_tag = (
                    f" (v{wf_subject['pinned_revision']})"
                    if wf_subject.get("pinned_revision") is not None
                    else ""
                )
                title = f"{wf_ticket_kind} · {wf_subject['title']}{rev_tag}"[:240]
                title_source = "workflow_subject"
            else:
                title = f"{wf_title or wf_ticket_kind} · {record_id}"[:240]
                title_source = "workflow_kind"
        cmeta = chain_meta or {}
        workflow_view = {
            "material": material,
            "ticket_kind": wf_ticket_kind,
            "title": wf_title,
            "description": wf_description,
            "guide": (
                wf_definition.get("guide")
                if isinstance(wf_definition.get("guide"), str)
                else None
            ),
            "input_schema": _workflow_field_schema(wf_definition.get("input")),
            "output_schema": _workflow_field_schema(wf_definition.get("output")),
            "input": _visible_domain_block(visible_domain, "input"),
            "output": _visible_domain_block(visible_domain, "output"),
            "routes": wf_routes,
            "input_pins": _input_pins_info(
                visible_record,
                ticket_status=status_analysis["normalized"],
                state=state,
                operator=operator,
                acl=acl,
                subject_cache=subject_cache,
            ),
            "assignee": wf_definition["assignee"],
            "assignee_label": _role_label(config, wf_definition["assignee"]),
            "claim": wf_definition.get("claim", "active"),
            "outcomes": list(wf_definition.get("outcomes") or ()),
            "on_result": wf_flat_on_result,
            "outcome_route": wf_outcome["route"] if wf_outcome else None,
            "next_kind": wf_outcome["next_kind"] if wf_outcome else None,
            "subject": wf_subject,
            "parent": wf_parent,
            "chain_step": cmeta.get("chain_step", 1),
            "is_latest_in_chain": cmeta.get("is_latest_in_chain", True),
            "chain_size": cmeta.get("chain_size", 1),
        }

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
        **({"workflow": workflow_view} if workflow_view is not None else {}),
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


def _normalize_filters(
    status,
    kind,
    role,
    dispatch_mode,
    eligibility,
    q,
    workflow_kind=None,
    latest_only=False,
    task_type=None,
    stage=None,
    priority=None,
):
    result = {
        "status": _clean_filter(status, lower=True),
        "kind": _clean_filter(kind, lower=True),
        "role": _clean_filter(role),
        "dispatch_mode": _clean_filter(dispatch_mode, lower=True),
        "eligibility": _clean_filter(eligibility, lower=True),
        "q": _clean_filter(q, lower=True) or "",
    }
    wf_kind = _clean_filter(workflow_kind)
    if wf_kind is not None:
        result["workflow_kind"] = wf_kind
    if latest_only:
        result["latest_only"] = True
    task_type_value = _clean_filter(task_type)
    if task_type_value is not None:
        result["task_type"] = task_type_value
    stage_value = _clean_filter(stage)
    if stage_value is not None:
        result["stage"] = stage_value
    priority_value = _clean_filter(priority)
    if priority_value is not None:
        result["priority"] = priority_value.upper()
    return result


def _task_haystack(view):
    parts = [view.get("title") or "", view.get("summary") or ""]
    for key in (
        "type_id",
        "type_title",
        "type_description",
        "outcome",
        "outcome_label",
        "priority",
        "priority_label",
        "waiting_reason",
    ):
        value = view.get(key)
        if isinstance(value, str) and value:
            parts.append(value)
    stage = view.get("stage") if isinstance(view.get("stage"), dict) else {}
    for key in ("id", "title", "description"):
        value = stage.get(key)
        if isinstance(value, str) and value:
            parts.append(value)
    assignee = view.get("assignee") if isinstance(view.get("assignee"), dict) else {}
    for key in ("role_id", "role_label", "instance_id"):
        value = assignee.get(key)
        if isinstance(value, str) and value:
            parts.append(value)
    wf = view.get("workflow")
    if isinstance(wf, dict):
        if isinstance(wf.get("ticket_kind"), str):
            parts.append(wf["ticket_kind"])
        sub = wf.get("subject")
        if isinstance(sub, dict) and isinstance(sub.get("title"), str):
            parts.append(sub["title"])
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
    if filters.get("workflow_kind") is not None:
        wf = view.get("workflow") if isinstance(view.get("workflow"), dict) else {}
        if wf.get("ticket_kind") != filters["workflow_kind"]:
            return False
    if filters.get("latest_only"):
        wf = view.get("workflow")
        if isinstance(wf, dict) and wf.get("is_latest_in_chain") is False:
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
    task_type_filter = filters.get("task_type")
    if task_type_filter is not None:
        value = view.get("type_id")
        if not isinstance(value, str) or value.casefold() != task_type_filter.casefold():
            return False
    stage_filter = filters.get("stage")
    if stage_filter is not None:
        stage = view.get("stage") if isinstance(view.get("stage"), dict) else {}
        if stage.get("id") != stage_filter:
            return False
    priority_filter = filters.get("priority")
    if priority_filter is not None:
        value = view.get("priority")
        if not isinstance(value, str) or value.upper() != priority_filter:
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
    seen_modes = {item["id"] for item in dispatch_modes}
    extra_modes = []
    for view in views:
        dispatch = view.get("dispatch") if isinstance(view.get("dispatch"), dict) else {}
        mode = dispatch.get("mode")
        if (
            isinstance(mode, str)
            and mode
            and mode not in seen_modes
        ):
            seen_modes.add(mode)
            label = dispatch.get("label")
            if not isinstance(label, str) or not label:
                label = _DISPATCH_LABELS.get(mode, mode)
            extra_modes.append({"id": mode, "label": label})
    if extra_modes:
        dispatch_modes.extend(sorted(extra_modes, key=lambda item: item["id"]))
    wf = workflow_spec(config)
    workflow_kinds = (
        [
            {
                "id": task_kind,
                "label": task_kind,
                "assignee": definition["assignee"],
                "assignee_label": _role_label(config, definition["assignee"]),
            }
            for task_kind, definition in wf["tasks"].items()
        ]
        if wf
        else []
    )
    facets = {
        "kinds": kinds,
        "roles": roles,
        "dispatch_modes": dispatch_modes,
    }
    if workflow_kinds:
        facets["workflow_kinds"] = workflow_kinds
    contract_views = [
        view
        for view in views
        if view.get("projection") == _TASK_CONTRACT_PROJECTION
    ]
    if contract_views or _task_contract_spec(config) is not None:
        type_labels = {}
        stage_labels = {}
        priority_labels = {}
        for view in contract_views:
            type_id = view.get("type_id")
            if isinstance(type_id, str) and type_id and type_id not in type_labels:
                type_labels[type_id] = view.get("type_title") or type_id
            stage = view.get("stage") if isinstance(view.get("stage"), dict) else {}
            stage_id = stage.get("id")
            if isinstance(stage_id, str) and stage_id and stage_id not in stage_labels:
                stage_labels[stage_id] = stage.get("title") or stage_id
            priority = view.get("priority")
            if isinstance(priority, str) and priority and priority not in priority_labels:
                priority_labels[priority] = view.get("priority_label") or priority
        contract_spec = _task_contract_spec(config) or {}
        contract_type_order = [
            type_id for type_id in _contract_types(contract_spec)
            if isinstance(type_id, str) and type_id in type_labels
        ]
        contract_type_order.extend(
            sorted(set(type_labels) - set(contract_type_order))
        )
        stage_order = []
        for type_def in _contract_types(contract_spec).values():
            if not isinstance(type_def, dict):
                continue
            for entry in _contract_stage_entries(type_def):
                stage_id = entry.get("id")
                if (
                    isinstance(stage_id, str)
                    and stage_id in stage_labels
                    and stage_id not in stage_order
                ):
                    stage_order.append(stage_id)
        stage_order.extend(sorted(set(stage_labels) - set(stage_order)))
        priority_keys = [
            code for code in _TASK_PRIORITY_ORDER if code in priority_labels
        ]
        priority_keys.extend(
            sorted(set(priority_labels) - set(priority_keys))
        )
        facets["task_types"] = [
            {"id": type_id, "label": type_labels[type_id]}
            for type_id in contract_type_order
        ]
        facets["stages"] = [
            {"id": stage_id, "label": stage_labels[stage_id]}
            for stage_id in stage_order
        ]
        facets["priorities"] = [
            {"id": priority, "label": priority_labels[priority]}
            for priority in priority_keys
        ]
    return facets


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
    workflow_kind=None,
    latest_only=False,
    q="",
    cursor=None,
    limit=30,
    task_type=None,
    stage=None,
    priority=None,
):
    """Return one permission-filtered page of task center views."""
    config = state.config
    operator = _is_operator(principal)
    filters = _normalize_filters(
        status,
        kind,
        role,
        dispatch_mode,
        eligibility,
        q,
        workflow_kind=workflow_kind,
        latest_only=bool(latest_only),
        task_type=task_type,
        stage=stage,
        priority=priority,
    )
    cursor_key = _decode_cursor(cursor, filters) if cursor is not None else None

    with _read_view(state):
        acl = None if operator else state._guard(principal)
        control = state._control()

        grouped = {}
        for event_id, ref, event in _iter_events(control):
            grouped.setdefault(ref, []).append(event)

        contract_material = _task_contract_material(config)
        contract_records = {}
        if contract_material:
            states = getattr(config, "states", None)
            schema = states.get(contract_material) if isinstance(states, dict) else None
            if isinstance(schema, dict) and schema.get("scope", "shared") == "shared":
                store = getattr(state, "store", None)
                if store is not None and hasattr(store, "iter_records"):
                    include_local = bool(schema.get("offline_append", False))
                    for raw_record in store.iter_records(
                        contract_material,
                        "shared",
                        include_local=include_local,
                    ):
                        if not isinstance(raw_record, dict):
                            continue
                        if (
                            raw_record.get("record_type") == "board_internal"
                            or raw_record.get("board_removed")
                            or raw_record.get("board_anchor")
                        ):
                            continue
                        record_id = raw_record.get("id")
                        if not isinstance(record_id, str) or not record_id:
                            continue
                        if operator:
                            visible_record = raw_record
                        else:
                            try:
                                visible_record = acl.read(
                                    contract_material, raw_record
                                )
                            except ResearchError as exc:
                                if exc.code in {
                                    "permission_denied",
                                    "not_found_or_not_visible",
                                }:
                                    continue
                                raise
                            if not isinstance(visible_record, dict) or not visible_record:
                                continue
                        contract_records[(contract_material, record_id)] = (
                            raw_record,
                            visible_record,
                        )

        visible_sources = []
        for material, record_id in sorted(set(grouped) | set(contract_records)):
            ref = (material, record_id)
            if ref in contract_records:
                raw_record, visible_record = contract_records[ref]
                visible_sources.append((
                    material,
                    record_id,
                    raw_record,
                    visible_record,
                    grouped.get(ref, []),
                ))
                continue
            if ref not in grouped:
                continue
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
        wf = workflow_spec(config)
        wf_material = wf["material"] if wf else None
        if wf_material and contract_material and wf_material == contract_material:
            wf_material = None
        visible_records_map = {
            (m, r): vis for m, r, _raw, vis, _ev in visible_sources
        }
        chain_index, _parent_of, _children_of = _build_workflow_chain_index(
            wf_material, visible_records_map
        )
        subject_cache = {}
        views = []
        for material, record_id, raw_record, visible_record, events in visible_sources:
            ref = (material, record_id)
            if _is_task_contract_material(config, material):
                view, _analysis = _build_contract_task_view(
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
                    state=state,
                    operator=operator,
                    acl=acl,
                    subject_cache=subject_cache,
                    include_detail=False,
                )
            else:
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
                    state=state,
                    operator=operator,
                    acl=acl,
                    subject_cache=subject_cache,
                    chain_meta=chain_index.get(ref),
                )
            views.append(view)

    workflow_summary = _build_workflow_summary(config, views)
    contract_summary = _build_task_contract_summary(config, views)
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
    response = {
        "items": items,
        "next_cursor": next_cursor,
        "summary": summary,
        "facets": _build_facets(config, views),
        "generated_at": utc_now(),
    }
    if workflow_summary is not None:
        response["workflow"] = workflow_summary
    if contract_summary is not None:
        response["task_contract"] = contract_summary
    return response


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
    is_contract = _is_task_contract_material(config, material)

    with _read_view(state):
        states = getattr(config, "states", None)
        schema = states.get(material) if isinstance(states, dict) else None
        if not isinstance(schema, dict) or schema.get("scope", "shared") != "shared":
            raise ResearchError("not_found_or_not_visible", "Task is absent or not visible")
        control = state._control()
        events = _events_for_source(control, material, record_id)
        if not events and not is_contract:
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
        wf = workflow_spec(config)
        wf_material = wf["material"] if wf else None
        if wf_material and is_contract and wf_material == material:
            wf_material = None
        chain_index = {}
        workflow_chain = []
        if wf_material == material:
            grouped_wf = {}
            for _eid, ref, ev in _iter_events(control):
                if ref[0] == wf_material:
                    grouped_wf.setdefault(ref, []).append(ev)
            wf_visible = {}
            for ref in grouped_wf:
                if ref == target:
                    wf_visible[ref] = visible_record
                else:
                    ctx = _source_context(state, operator, acl, ref[0], ref[1])
                    if ctx is not None:
                        wf_visible[ref] = ctx[1]
            chain_index, _parent_of, children_of = _build_workflow_chain_index(
                wf_material, wf_visible
            )
            current_meta = chain_index.get(target)
            if current_meta:
                root = current_meta["root_ref"]
                component = []
                visited = {root}
                queue = [root]
                while queue:
                    node = queue.pop(0)
                    component.append(node)
                    for child in sorted(children_of.get(node, ()), key=lambda r: (
                        (wf_visible[r].get("created_at") or ""),
                        r[1],
                    )):
                        if child not in visited:
                            visited.add(child)
                            queue.append(child)
                component.sort(key=lambda r: (
                    chain_index[r]["chain_step"],
                    wf_visible[r].get("created_at") or "",
                    r[1],
                ))
                for ref in component:
                    rec = wf_visible[ref]
                    dom = rec.get("domain") if isinstance(rec.get("domain"), dict) else {}
                    tk, tdef = _workflow_ticket_def(config, ref[0], rec)
                    if not tdef:
                        continue
                    c_events = grouped_wf.get(ref, [])
                    c_claims, c_execs = _task_control_entries(control, ref[0], ref[1], c_events)
                    c_norm = normalize_status(
                        rec,
                        c_events,
                        claims={k: v for k, v in c_claims if isinstance(k, str)},
                        executions={k: v for k, v in c_execs},
                        source={"material": ref[0], "id": ref[1]},
                        workflow_task=tdef,
                    )
                    wf_out = _workflow_outcome_info(rec.get("status"), tdef)
                    if wf_out is None and isinstance(c_norm.get("outcome"), str):
                        wf_out = _workflow_outcome_info(c_norm["outcome"], tdef)
                    note_reason = (rec.get("status_note") or {}).get("reason")
                    workflow_chain.append({
                        "task_id": encode_task_id(ref[0], ref[1]),
                        "record_id": ref[1],
                        "chain_step": chain_index[ref]["chain_step"],
                        "ticket_kind": tk,
                        "assignee": tdef["assignee"],
                        "assignee_label": _role_label(config, tdef["assignee"]),
                        "normalized_status": c_norm["normalized"],
                        "raw_status": rec.get("status"),
                        "outcome": c_norm["outcome"],
                        "outcome_route": wf_out["route"] if wf_out else None,
                        "next_kind": wf_out["next_kind"] if wf_out else None,
                        "summary": dom.get("summary") if isinstance(dom.get("summary"), str) else None,
                        "reason": note_reason if isinstance(note_reason, str) and note_reason.strip() else None,
                        "subject_revision": dom.get("subject_revision")
                        if isinstance(dom.get("subject_revision"), int)
                        and not isinstance(dom.get("subject_revision"), bool)
                        else None,
                        "created_at": rec.get("created_at"),
                        "updated_at": rec.get("updated_at"),
                        "is_current": ref == target,
                    })

        if is_contract:
            view, status_analysis = _build_contract_task_view(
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
                state=state,
                operator=operator,
                acl=acl,
                subject_cache={},
                include_detail=True,
            )
        else:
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
                state=state,
                operator=operator,
                acl=acl,
                subject_cache={},
                chain_meta=chain_index.get(target),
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
        if is_contract:
            status_basis["lifecycle_status"] = view.get("lifecycle_status")
            status_basis["lifecycle_status_raw"] = view.get("lifecycle_status_raw")
            occurrences = []
        else:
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

        detail_fields = _detail_fields(config, material, visible_record)
        if is_contract and isinstance(view.get("stage_results"), list):
            for field in detail_fields:
                if field.get("key") == "stage_results":
                    field["value"] = copy.deepcopy(view["stage_results"])
        result = dict(view)
        result.update({
            "fields": detail_fields,
            "status_basis": status_basis,
            "counts_by_status": copy.deepcopy(status_analysis["counts_by_status"]),
            "occurrences": occurrences,
            "executions": executions,
            "actions": actions,
            **({"workflow_chain": workflow_chain} if workflow_chain else {}),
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
